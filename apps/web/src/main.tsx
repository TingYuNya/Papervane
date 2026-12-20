import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { createBrowserRouter, RouterProvider } from 'react-router-dom'
import App from './App'
import './styles.css'

if (import.meta.env.VITE_LOCAL_PREVIEW === 'true') {
  // Sample status numbers do not designate real posts. Keep preview navigation local.
  const stayLocal = (event: MouseEvent) => {
    const link = event.target instanceof Element ? event.target.closest('a') : null
    if (link && link.origin !== window.location.origin) {
      event.preventDefault()
      window.alert('这是模拟数据。本机体验不会打开外部账号、频道或原帖。')
    }
  }
  document.addEventListener('click', stayLocal, true)
  document.addEventListener('auxclick', stayLocal, true)
}

const router = createBrowserRouter([{ path: '*', element: <App /> }])
createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <RouterProvider router={router} />
  </StrictMode>,
)
