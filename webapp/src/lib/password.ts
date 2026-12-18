/**
 * Password rules shared by the first-run screen and the settings dialog.
 *
 * The server owns the authoritative check (`POST /auth/setup` and
 * `POST /auth/password` answer 400 for a short password); these helpers only
 * mirror the floor so a form reports it before a round trip.
 */

/** Minimum length the server accepts for a new password. */
export const MIN_PASSWORD_LENGTH = 8;

/** Message for a password shorter than the server's floor; null when long enough. */
export function passwordLengthError(password: string): string | null {
  // Count code points, not UTF-16 units: Python's len() counts characters, so
  // an emoji must not pass the client check only to be rejected by the server.
  if ([...password].length >= MIN_PASSWORD_LENGTH) return null;
  return `Пароль должен быть не короче ${MIN_PASSWORD_LENGTH} символов.`;
}

/** Message when the repeat field differs from the password; null when equal. */
export function passwordMismatchError(password: string, repeat: string): string | null {
  if (password === repeat) return null;
  return "Пароли не совпадают.";
}
