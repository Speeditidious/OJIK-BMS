export function guardUpdate<T>(isLocked: () => boolean, update: (patch: T) => void): (patch: T) => void;
