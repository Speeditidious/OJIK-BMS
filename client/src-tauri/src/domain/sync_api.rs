use std::sync::{Arc, Mutex, PoisonError};
use std::time::Duration;

use anyhow::anyhow;
use reqwest::{header::RETRY_AFTER, Client, Method, Response, StatusCode};
use serde::{de::DeserializeOwned, Deserialize, Serialize};
use serde_json::Value;
use tauri::AppHandle;
use tokio::time::sleep;

use crate::domain::auth;

const API_REQUEST_TIMEOUT_SECS: u64 = 300;
const API_REQUEST_MAX_ATTEMPTS: usize = 3;

#[derive(Debug, Clone, Serialize)]
pub struct ScoreItem {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub scorehash: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub fumen_sha256: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub fumen_md5: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub fumen_hash_others: Option<String>,
    pub client_type: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub clear_type: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub notes: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub exscore: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub max_combo: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub min_bp: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub judgments: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub options: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub play_count: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub clear_count: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub recorded_at: Option<String>,
    #[serde(skip_serializing_if = "Vec::is_empty", default)]
    pub song_hashes: Vec<SongHash>,
}

#[derive(Debug, Clone, Serialize)]
pub struct SongHash {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub song_md5: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub song_sha256: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct PlayerStats {
    pub client_type: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub playcount: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub clearcount: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub playtime: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub judgments: Option<Value>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct SyncResponse {
    pub synced_scores: i64,
    pub inserted_scores: i64,
    #[serde(default)]
    pub skipped_scores: i64,
    #[serde(default)]
    pub metadata_updated: i64,
    #[serde(default)]
    pub has_event_metadata_changes: bool,
    #[serde(default)]
    pub errors: Vec<String>,
    #[serde(default)]
    pub debug_updates: Vec<serde_json::Value>,
    /// Explicit per-item acknowledgments (fingerprint protocol 1); absent means resend.
    #[serde(default)]
    pub cacheable_indices: Option<Vec<usize>>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct KnownHashes {
    #[serde(default)]
    pub complete_sha256: Vec<String>,
    #[serde(default)]
    pub complete_md5: Vec<String>,
    #[serde(default)]
    pub partial_sha256: Vec<String>,
    #[serde(default)]
    pub partial_md5: Vec<String>,
    #[serde(default)]
    pub keymode_missing_md5: Vec<String>,
    #[serde(default)]
    pub bpm_min_missing_md5: Vec<String>,
}

/// Where request credentials come from (the app's token storage; tests
/// substitute an in-memory store).
#[derive(Clone)]
enum Credentials {
    App(AppHandle),
    #[cfg(test)]
    Test(Arc<test_credentials::TokenStore>),
}

impl Credentials {
    fn access_token(&self) -> Option<String> {
        match self {
            Self::App(app) => auth::load_access_token(app),
            #[cfg(test)]
            Self::Test(store) => store.access_token(),
        }
    }

    fn refresh_token(&self) -> Option<String> {
        match self {
            Self::App(app) => auth::load_refresh_token(app),
            #[cfg(test)]
            Self::Test(store) => store.refresh_token(),
        }
    }

    async fn refresh(&self, api_url: &str) -> anyhow::Result<bool> {
        match self {
            Self::App(app) => auth::refresh_access_token(app, api_url).await,
            #[cfg(test)]
            Self::Test(store) => Ok(store.refresh()),
        }
    }
}

/// The one account an `ApiClient` authenticates as. It is bound by the
/// subject of the first token the client attaches; afterwards every request
/// is checked against the exact token it carries, so a logout/login to
/// another account mid-run aborts instead of mixing accounts (no gap between
/// a check and the request). A refreshed token of the same account passes.
#[derive(Clone, Default)]
struct AccountPin(Arc<Mutex<Option<String>>>);

impl AccountPin {
    /// Bind (first use) or verify the account of a token about to be sent.
    /// A token naming no account cannot prove its identity: re-login.
    fn admit(&self, token: &str) -> anyhow::Result<()> {
        let subject = auth::token_subject(token).ok_or_else(auth::reauth_required_error)?;
        let mut pinned = self.0.lock().unwrap_or_else(PoisonError::into_inner);
        match pinned.as_deref() {
            None => {
                *pinned = Some(subject);
                Ok(())
            }
            Some(account) if account == subject => Ok(()),
            Some(_) => Err(auth::account_changed_error()),
        }
    }

    /// Verify, without binding, that a refresh token belongs to the bound account.
    fn check(&self, token: &str) -> anyhow::Result<()> {
        let subject = auth::token_subject(token).ok_or_else(auth::reauth_required_error)?;
        match self.account() {
            Some(account) if account != subject => Err(auth::account_changed_error()),
            _ => Ok(()),
        }
    }

    fn account(&self) -> Option<String> {
        self.0
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .clone()
    }
}

/// API client of one sync run. All of its authenticated requests carry the
/// credentials of a single account (see `AccountPin`).
#[derive(Clone)]
pub struct ApiClient {
    client: Client,
    api_url: String,
    credentials: Credentials,
    account: AccountPin,
    pub debug_mode: bool,
}

impl ApiClient {
    pub fn new(api_url: String, app: AppHandle, debug_mode: bool) -> anyhow::Result<Self> {
        Self::with_credentials(api_url, Credentials::App(app), debug_mode)
    }

    fn with_credentials(
        api_url: String,
        credentials: Credentials,
        debug_mode: bool,
    ) -> anyhow::Result<Self> {
        let client = Client::builder()
            .danger_accept_invalid_certs(is_local_url(&api_url))
            .connect_timeout(Duration::from_secs(15))
            .timeout(Duration::from_secs(API_REQUEST_TIMEOUT_SECS))
            .build()?;
        Ok(Self {
            client,
            api_url,
            credentials,
            account: AccountPin::default(),
            debug_mode,
        })
    }

    pub async fn sync_scores(
        &self,
        scores: &[ScoreItem],
        player_stats: &[PlayerStats],
        is_final_batch: bool,
        has_previous_score_changes: bool,
        fingerprint_ack: bool,
    ) -> anyhow::Result<SyncResponse> {
        let path = if self.debug_mode {
            "/sync/?debug=true"
        } else {
            "/sync/"
        };
        self.request_json_decoded(
            Method::POST,
            path,
            &serde_json::json!({
                "scores": scores,
                "player_stats": player_stats,
                "is_final_batch": is_final_batch,
                "has_previous_score_changes": has_previous_score_changes,
                "fingerprint_ack": fingerprint_ack,
            }),
        )
        .await
    }

    /// Lightweight optional capability lookup: one attempt, no retry delays
    /// (the caller bounds it with a total deadline). `Ok(None)` means the
    /// endpoint does not exist (an old server); any other failure is an error.
    pub async fn fetch_sync_capabilities(
        &self,
    ) -> anyhow::Result<Option<crate::domain::upload_cache::SyncCapabilities>> {
        let url = format!("{}/sync/capabilities", self.api_url);
        let response = self
            .send_authorized_request(Method::GET, &url, None)
            .await?;
        if response.status() == StatusCode::NOT_FOUND {
            return Ok(None);
        }
        Ok(Some(ensure_success(response).await?.json().await?))
    }

    /// Server account identity used to scope local upload fingerprints. It must
    /// be the account this client's requests are bound to; anything else
    /// (including an unverifiable answer) is an error, never a scope.
    pub async fn fetch_current_user_id(&self) -> anyhow::Result<String> {
        let body = self
            .request_decoded::<Value>(Method::GET, "/users/me")
            .await?;
        let id = body
            .get("id")
            .and_then(Value::as_str)
            .map(|id| id.trim().to_ascii_lowercase())
            .ok_or_else(|| anyhow!("/users/me returned no id"))?;
        if self.account.account().as_deref() != Some(id.as_str()) {
            return Err(auth::account_changed_error());
        }
        Ok(id)
    }

    pub async fn fetch_today_improvement_count(&self) -> anyhow::Result<Option<i64>> {
        let today = time::OffsetDateTime::now_utc().date().to_string();
        let body = self
            .request_decoded::<Value>(
                Method::GET,
                &format!("/analysis/recent-updates?date={today}&limit=1"),
            )
            .await?;
        Ok(body
            .get("day_summary")
            .and_then(|summary| summary.get("total_updates"))
            .and_then(Value::as_i64))
    }

    pub async fn fetch_known_hashes(&self) -> anyhow::Result<KnownHashes> {
        self.request_decoded(Method::GET, "/fumens/known-hashes")
            .await
    }

    pub async fn post_json<T>(&self, path: &str, payload: &Value) -> anyhow::Result<T>
    where
        T: DeserializeOwned,
    {
        self.request_json_decoded(Method::POST, path, payload).await
    }

    async fn request_decoded<T>(&self, method: Method, path: &str) -> anyhow::Result<T>
    where
        T: DeserializeOwned,
    {
        self.request_decoded_with_payload(method, path, None).await
    }

    async fn request_json_decoded<T>(
        &self,
        method: Method,
        path: &str,
        payload: &Value,
    ) -> anyhow::Result<T>
    where
        T: DeserializeOwned,
    {
        self.request_decoded_with_payload(method, path, Some(payload))
            .await
    }

    async fn request_decoded_with_payload<T>(
        &self,
        method: Method,
        path: &str,
        payload: Option<&Value>,
    ) -> anyhow::Result<T>
    where
        T: DeserializeOwned,
    {
        let url = format!("{}{}", self.api_url, path);
        let mut last_error: Option<anyhow::Error> = None;

        for attempt in 1..=API_REQUEST_MAX_ATTEMPTS {
            match self
                .send_authorized_request(method.clone(), &url, payload)
                .await
            {
                Ok(response) => {
                    let status = response.status();
                    if is_retryable_status(status) {
                        let delay =
                            retry_after_delay(&response).unwrap_or_else(|| retry_delay(attempt));
                        let text = response.text().await.unwrap_or_default();
                        let error = anyhow!("HTTP {status}: {}", trim_for_log(&text))
                            .context("server request failed");
                        if attempt < API_REQUEST_MAX_ATTEMPTS {
                            log_retry(&method, path, attempt, &error);
                            sleep(delay).await;
                            last_error = Some(error);
                            continue;
                        }
                        return Err(error);
                    }

                    let response = ensure_success(response).await?;
                    match response.json::<T>().await {
                        Ok(body) => return Ok(body),
                        Err(error) => {
                            let retryable = is_retryable_reqwest_error(&error);
                            let error = anyhow!(error).context("server response read failed");
                            if retryable && attempt < API_REQUEST_MAX_ATTEMPTS {
                                log_retry(&method, path, attempt, &error);
                                sleep(retry_delay(attempt)).await;
                                last_error = Some(error);
                                continue;
                            }
                            return Err(error);
                        }
                    }
                }
                Err(error) => {
                    if is_retryable_anyhow_error(&error) && attempt < API_REQUEST_MAX_ATTEMPTS {
                        log_retry(&method, path, attempt, &error);
                        sleep(retry_delay(attempt)).await;
                        last_error = Some(error);
                        continue;
                    }
                    return Err(error);
                }
            }
        }

        Err(last_error.unwrap_or_else(|| anyhow!("server request failed")))
    }

    async fn send_authorized_request(
        &self,
        method: Method,
        url: &str,
        payload: Option<&Value>,
    ) -> anyhow::Result<Response> {
        let response = self
            .send_request(method.clone(), url, payload, true)
            .await?;
        if response.status() != StatusCode::UNAUTHORIZED {
            return Ok(response);
        }

        log::debug!(target: "sync_api", "send_authorized_request: 401 received, attempting token refresh");
        // Never refresh (rotate) another account's session on behalf of this run.
        if let Some(refresh_token) = self.credentials.refresh_token() {
            self.account.check(&refresh_token)?;
        }
        if !self.credentials.refresh(&self.api_url).await? {
            // Tagged error so commands/sync.rs can distinguish "user must
            // re-login" from generic sync failures and emit auth:reauth-required.
            return Err(auth::reauth_required_error());
        }

        let response = self.send_request(method, url, payload, true).await?;
        if response.status() == StatusCode::UNAUTHORIZED {
            return Err(auth::reauth_required_error());
        }
        Ok(response)
    }

    async fn send_request(
        &self,
        method: Method,
        url: &str,
        payload: Option<&Value>,
        authenticated: bool,
    ) -> anyhow::Result<Response> {
        let mut request = self.client.request(method, url);
        if let Some(payload) = payload {
            request = request.json(payload);
        }
        if authenticated {
            if let Some(token) = self.credentials.access_token() {
                // Checked against the very token sent: no check/use gap.
                self.account.admit(&token)?;
                request = request.bearer_auth(token);
            } else {
                log::debug!(target: "sync_api", "send_request: no access_token in storage; sending unauthenticated");
            }
        }
        Ok(request.send().await?)
    }
}

async fn ensure_success(response: Response) -> anyhow::Result<Response> {
    if response.status().is_success() {
        return Ok(response);
    }
    let status = response.status();
    let text = response.text().await.unwrap_or_default();
    Err(anyhow!("HTTP {status}: {}", trim_for_log(&text)).context("server request failed"))
}

fn trim_for_log(text: &str) -> String {
    const CAP: usize = 300;
    if text.len() > CAP {
        format!("{}...", &text[..CAP])
    } else {
        text.to_string()
    }
}

fn is_retryable_status(status: StatusCode) -> bool {
    matches!(
        status,
        StatusCode::REQUEST_TIMEOUT
            | StatusCode::TOO_MANY_REQUESTS
            | StatusCode::INTERNAL_SERVER_ERROR
            | StatusCode::BAD_GATEWAY
            | StatusCode::SERVICE_UNAVAILABLE
            | StatusCode::GATEWAY_TIMEOUT
    )
}

fn is_retryable_reqwest_error(error: &reqwest::Error) -> bool {
    error.is_timeout() || error.is_connect() || error.is_request()
}

fn is_retryable_anyhow_error(error: &anyhow::Error) -> bool {
    error.chain().any(|cause| {
        cause
            .downcast_ref::<reqwest::Error>()
            .is_some_and(is_retryable_reqwest_error)
    })
}

fn retry_after_delay(response: &Response) -> Option<Duration> {
    let seconds = response
        .headers()
        .get(RETRY_AFTER)?
        .to_str()
        .ok()?
        .parse::<u64>()
        .ok()?;
    Some(Duration::from_secs(seconds.min(30)))
}

fn retry_delay(attempt: usize) -> Duration {
    match attempt {
        1 => Duration::from_secs(2),
        2 => Duration::from_secs(5),
        _ => Duration::from_secs(10),
    }
}

fn log_retry(method: &Method, path: &str, attempt: usize, error: &anyhow::Error) {
    log::debug!(
        target: "sync_api",
        "api request failed transiently; retrying {method} {path} (attempt {}/{}) after: {error:#}",
        attempt + 1,
        API_REQUEST_MAX_ATTEMPTS
    );
}

fn is_local_url(url: &str) -> bool {
    url.contains("://localhost") || url.contains("://127.0.0.1") || url.contains("://[::1]")
}

#[cfg(test)]
impl ApiClient {
    /// A client whose credentials come from an in-memory token store.
    pub(crate) fn for_test(api_url: &str, store: Arc<test_credentials::TokenStore>) -> Self {
        Self::with_credentials(api_url.to_string(), Credentials::Test(store), false).unwrap()
    }
}

/// In-memory stand-in for the app's token storage (login/logout/refresh).
#[cfg(test)]
pub(crate) mod test_credentials {
    use std::sync::Mutex;

    use base64::Engine;

    #[derive(Default)]
    struct Tokens {
        access: Option<String>,
        refresh: Option<String>,
        refreshed: Option<(String, String)>,
        refresh_calls: usize,
    }

    #[derive(Default)]
    pub struct TokenStore(Mutex<Tokens>);

    /// An unsigned JWT-shaped token for `subject`; `tag` makes tokens distinct.
    pub fn jwt(subject: &str, tag: &str) -> String {
        let encode = |value: serde_json::Value| {
            base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(value.to_string())
        };
        format!(
            "{}.{}.sig-{tag}",
            encode(serde_json::json!({"alg": "HS256", "typ": "JWT"})),
            encode(serde_json::json!({"sub": subject, "type": "access", "tag": tag})),
        )
    }

    impl TokenStore {
        pub fn logged_in(subject: &str, tag: &str) -> std::sync::Arc<Self> {
            let store = Self::default();
            store.login(subject, tag);
            std::sync::Arc::new(store)
        }

        /// What the app storage holds after a login (logout + login switches account).
        pub fn login(&self, subject: &str, tag: &str) {
            let mut tokens = self.0.lock().unwrap();
            tokens.access = Some(jwt(subject, tag));
            tokens.refresh = Some(jwt(subject, &format!("{tag}-refresh")));
        }

        pub fn set_raw_access(&self, token: &str) {
            self.0.lock().unwrap().access = Some(token.to_string());
        }

        /// Tokens a successful refresh will store.
        pub fn on_refresh(&self, subject: &str, tag: &str) {
            self.0.lock().unwrap().refreshed =
                Some((jwt(subject, tag), jwt(subject, &format!("{tag}-refresh"))));
        }

        pub fn refresh_calls(&self) -> usize {
            self.0.lock().unwrap().refresh_calls
        }

        pub(super) fn access_token(&self) -> Option<String> {
            self.0.lock().unwrap().access.clone()
        }

        pub(super) fn refresh_token(&self) -> Option<String> {
            self.0.lock().unwrap().refresh.clone()
        }

        pub(super) fn refresh(&self) -> bool {
            let mut tokens = self.0.lock().unwrap();
            tokens.refresh_calls += 1;
            match tokens.refreshed.take() {
                Some((access, refresh)) => {
                    tokens.access = Some(access);
                    tokens.refresh = Some(refresh);
                    true
                }
                None => false,
            }
        }
    }
}

/// Minimal local HTTP/1.1 server recording each request's bearer token.
#[cfg(test)]
pub(crate) mod test_http {
    use std::io::{BufRead, BufReader, Read, Write};
    use std::net::TcpListener;
    use std::sync::{Arc, Mutex};

    #[derive(Debug, Clone)]
    pub struct Request {
        pub method: String,
        pub path: String,
        pub bearer: Option<String>,
        pub body: String,
    }

    impl Request {
        /// Account the request was authenticated as (its token's subject).
        pub fn account(&self) -> Option<String> {
            self.bearer
                .as_deref()
                .and_then(crate::domain::auth::token_subject)
        }
    }

    pub struct Server {
        pub url: String,
        requests: Arc<Mutex<Vec<Request>>>,
    }

    impl Server {
        /// `handler` answers (status, JSON body); it runs while the client waits,
        /// so it can also model a login happening during an in-flight request.
        pub fn start(handler: impl Fn(&Request) -> (u16, String) + Send + 'static) -> Self {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let url = format!("http://{}", listener.local_addr().unwrap());
            let requests = Arc::new(Mutex::new(Vec::new()));
            let recorded = requests.clone();
            std::thread::spawn(move || {
                for stream in listener.incoming() {
                    let Ok(mut stream) = stream else { return };
                    let mut reader = BufReader::new(stream.try_clone().unwrap());
                    let mut line = String::new();
                    if reader.read_line(&mut line).unwrap_or(0) == 0 {
                        continue;
                    }
                    let mut parts = line.split_whitespace();
                    let method = parts.next().unwrap_or_default().to_string();
                    let path = parts.next().unwrap_or_default().to_string();
                    let (mut length, mut bearer) = (0usize, None);
                    loop {
                        let mut header = String::new();
                        reader.read_line(&mut header).unwrap();
                        let header = header.trim_end();
                        if header.is_empty() {
                            break;
                        }
                        let (name, value) = header.split_once(':').unwrap_or((header, ""));
                        let value = value.trim();
                        match name.to_ascii_lowercase().as_str() {
                            "content-length" => length = value.parse().unwrap_or(0),
                            "authorization" => {
                                bearer = value.strip_prefix("Bearer ").map(str::to_string)
                            }
                            _ => {}
                        }
                    }
                    let mut body = vec![0; length];
                    reader.read_exact(&mut body).unwrap();
                    let request = Request {
                        method,
                        path,
                        bearer,
                        body: String::from_utf8_lossy(&body).to_string(),
                    };
                    recorded.lock().unwrap().push(request.clone());
                    let (status, body) = handler(&request);
                    let _ = write!(
                        stream,
                        "HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                        body.len()
                    );
                    let _ = stream.flush();
                }
            });
            Self { url, requests }
        }

        pub fn requests(&self) -> Vec<Request> {
            self.requests.lock().unwrap().clone()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::test_credentials::{jwt, TokenStore};
    use super::test_http::Server;
    use super::*;

    const A: &str = "0f3c2a5e-0000-4000-8000-00000000000a";
    const B: &str = "0f3c2a5e-0000-4000-8000-00000000000b";

    fn block_on<F: std::future::Future>(future: F) -> F::Output {
        tauri::async_runtime::block_on(future)
    }

    fn me(id: &str) -> (u16, String) {
        (200, serde_json::json!({ "id": id }).to_string())
    }

    #[test]
    fn same_account_token_refresh_keeps_the_run_bound() {
        let store = TokenStore::logged_in(A, "a1");
        store.on_refresh(A, "a2");
        let expired = jwt(A, "a1");
        let server = Server::start(move |request| {
            if request.bearer.as_deref() == Some(expired.as_str()) {
                (401, "{}".to_string())
            } else {
                me(A)
            }
        });
        let api = ApiClient::for_test(&server.url, store.clone());
        assert_eq!(block_on(api.fetch_current_user_id()).unwrap(), A);
        // A second call after the refresh still runs as the same account.
        assert_eq!(block_on(api.fetch_current_user_id()).unwrap(), A);
        assert_eq!(store.refresh_calls(), 1);
        let accounts: Vec<_> = server.requests().iter().map(|r| r.account()).collect();
        assert_eq!(accounts, vec![Some(A.to_string()); 3]);
    }

    #[test]
    fn login_to_another_account_mid_run_aborts_before_any_request_as_it() {
        let store = TokenStore::logged_in(A, "a1");
        let server = Server::start(|_| me(A));
        let api = ApiClient::for_test(&server.url, store.clone());
        block_on(api.fetch_current_user_id()).unwrap();
        // Topbar: logout + login as B while the sync keeps running.
        store.login(B, "b1");
        let error = block_on(api.sync_scores(&[], &[], true, false, true)).unwrap_err();
        assert!(auth::is_account_changed(&error), "{error:#}");
        assert_eq!(server.requests().len(), 1);
        // Logging back in as A (new tokens, same account) is accepted again.
        store.login(A, "a3");
        block_on(api.fetch_current_user_id()).unwrap();
        assert!(server
            .requests()
            .iter()
            .all(|r| r.account().as_deref() == Some(A)));
    }

    #[test]
    fn expired_token_never_refreshes_or_uses_the_newly_logged_in_account() {
        let store = TokenStore::logged_in(A, "a1");
        store.on_refresh(B, "b2");
        let inner = store.clone();
        // A's token expired while the user logged in as B during the request.
        let server = Server::start(move |_| {
            inner.login(B, "b1");
            (401, "{}".to_string())
        });
        let api = ApiClient::for_test(&server.url, store.clone());
        let error = block_on(api.fetch_current_user_id()).unwrap_err();
        assert!(auth::is_account_changed(&error), "{error:#}");
        assert_eq!(store.refresh_calls(), 0, "B's session must not be rotated");
        let requests = server.requests();
        assert_eq!(requests.len(), 1);
        assert_eq!(requests[0].account().as_deref(), Some(A));
    }

    #[test]
    fn account_identity_must_match_the_bound_credentials() {
        let store = TokenStore::logged_in(A, "a1");
        let server = Server::start(|_| me(B));
        let api = ApiClient::for_test(&server.url, store);
        let error = block_on(api.fetch_current_user_id()).unwrap_err();
        assert!(auth::is_account_changed(&error), "{error:#}");
    }

    #[test]
    fn a_token_that_names_no_account_is_never_sent() {
        let store = TokenStore::logged_in(A, "a1");
        store.set_raw_access("opaque-token");
        let server = Server::start(|_| me(A));
        let api = ApiClient::for_test(&server.url, store);
        let error = block_on(api.fetch_current_user_id()).unwrap_err();
        assert!(format!("{error:#}").contains(auth::REAUTH_REQUIRED_TAG));
        assert!(server.requests().is_empty());
    }

    #[test]
    fn token_subject_reads_the_server_user_id() {
        assert_eq!(auth::token_subject(&jwt(A, "x")).as_deref(), Some(A));
        assert_eq!(
            auth::token_subject(&jwt(&A.to_ascii_uppercase(), "x")).as_deref(),
            Some(A)
        );
        assert_eq!(auth::token_subject("a.b.c"), None);
        assert_eq!(auth::token_subject("opaque"), None);
    }
}
