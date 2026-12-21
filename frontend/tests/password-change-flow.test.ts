import assert from 'node:assert/strict'
import test from 'node:test'
import { createMemoryHistory, createRouter } from 'vue-router'
import { passwordChangeCompletion, shouldLeavePasswordChangePage } from '../src/utils/password-change-flow'

test('web re-authenticates after password change because tokenVersion rotates', () => {
  assert.deepEqual(passwordChangeCompletion(), { clearSession: true, redirectToLogin: true })
})

test('fresh login after changing password leaves the saved forced-change destination', () => {
  assert.equal(shouldLeavePasswordChangePage(true, true, 'ForceChangePassword'), false)
  assert.equal(shouldLeavePasswordChangePage(false, false, 'ForceChangePassword'), false)
  assert.equal(shouldLeavePasswordChangePage(true, false, 'ForceChangePassword'), true)
  assert.equal(shouldLeavePasswordChangePage(true, false, 'Dashboard'), false)
})

test('saved change-password redirect resolves to home after re-authentication', async () => {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', name: 'Home', component: {} },
      { path: '/login', name: 'Login', component: {} },
      { path: '/auth/change-password', name: 'ForceChangePassword', component: {} }
    ]
  })
  const auth = { isLogin: true, mustChangePassword: true }
  router.beforeEach((to) => {
    if (shouldLeavePasswordChangePage(auth.isLogin, auth.mustChangePassword, to.name)) {
      return { path: '/', replace: true }
    }
  })
  await router.push('/auth/change-password?redirect=/')
  const savedRedirect = router.currentRoute.value.fullPath
  auth.isLogin = false
  auth.mustChangePassword = false
  await router.push({ name: 'Login', query: { redirect: savedRedirect } })
  auth.isLogin = true
  await router.replace(String(router.currentRoute.value.query.redirect))
  assert.equal(router.currentRoute.value.name, 'Home')
})
