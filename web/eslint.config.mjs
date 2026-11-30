import { createRequire } from "module";

const require = createRequire(import.meta.url);
const nextCoreWebVitals = require("eslint-config-next/core-web-vitals");

// Hand-written type declarations for .mjs helper modules are not JavaScript.
export default [...nextCoreWebVitals, { ignores: ["**/*.d.mts"] }];
