/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_LOCAL_PREVIEW?: string
  readonly VITE_DEMO_AUTH?: string
}

interface ImportMeta {
  readonly env: ImportMetaEnv
}

interface Window {
  Telegram?: {
    WebApp?: {
      initData?: string
      ready?: () => void
      expand?: () => void
    }
  }
}
