const SESSION_KEYS = ['token', 'qm_folders', 'qm_ds_folders'];
const AUTH_NOTICE_KEY = 'qm_auth_notice';

/** Remove everything tied to the signed-in user from localStorage. */
export function clearSession() {
  SESSION_KEYS.forEach(key => localStorage.removeItem(key));
}

/** Sign out and reload into the login page (a full load resets all app state). */
export function logout(notice?: string) {
  clearSession();
  if (notice) sessionStorage.setItem(AUTH_NOTICE_KEY, notice);
  window.location.assign('/auth');
}

let redirecting = false;

/** Called when the API rejects the token (expired or revoked). */
export function handleUnauthorized() {
  if (redirecting) return;
  redirecting = true;
  logout('Your session has expired. Please sign in again.');
}

/** The message to show on the login page, if any (read-only, safe during render). */
export function peekAuthNotice(): string | null {
  return sessionStorage.getItem(AUTH_NOTICE_KEY);
}

export function clearAuthNotice() {
  sessionStorage.removeItem(AUTH_NOTICE_KEY);
}
