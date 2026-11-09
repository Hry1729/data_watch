export interface PasswordChangeCompletion {
  clearSession: true
  redirectToLogin: true
}

/** Changing a password rotates tokenVersion; the old access/refresh tokens are unusable. */
export function passwordChangeCompletion(): PasswordChangeCompletion {
  return { clearSession: true, redirectToLogin: true }
}

/** A completed password change must not be reopened by a saved login redirect. */
export function shouldLeavePasswordChangePage(
  isLogin: boolean,
  mustChangePassword: boolean,
  routeName: unknown
): boolean {
  return isLogin && !mustChangePassword && routeName === 'ForceChangePassword'
}
