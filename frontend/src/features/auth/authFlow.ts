export const SESSION_EXPIRED_MESSAGE = '登录状态已失效，请重新登录。'
export const PASSWORD_MISMATCH_MESSAGE = '两次输入的密码不一致'

export function passwordsMatch(password: string, confirmation: string): boolean {
  return password === confirmation
}

/** Switching to registration must not keep the default demo account name. */
export function nextAuthUsername(mode: 'login' | 'register', username: string): string {
  return mode === 'register' && username === 'admin' ? '' : username
}

/**
 * Session expiry is decided on the HTTP status, not on the error class, so the
 * rule can live in features/ without importing the API client.
 */
export function isSessionExpiredStatus(status: number | undefined): boolean {
  return status === 401
}

export function isAborted(error: unknown): boolean {
  return error instanceof Error && error.name === 'AbortError'
}
