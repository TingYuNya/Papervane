/// <reference types="vite/client" />

interface TelegramButton {
  show?: () => void
  hide?: () => void
  onClick?: (handler: () => void) => void
  offClick?: (handler: () => void) => void
}

interface TelegramWebApp {
  initData?: string
  version?: string
  ready?: () => void
  expand?: () => void
  close?: () => void
  isVersionAtLeast?: (version: string) => boolean
  setHeaderColor?: (color: string) => void
  setBackgroundColor?: (color: string) => void
  setBottomBarColor?: (color: string) => void
  disableVerticalSwipes?: () => void
  enableClosingConfirmation?: () => void
  disableClosingConfirmation?: () => void
  openLink?: (url: string) => void
  openTelegramLink?: (url: string) => void
  BackButton?: TelegramButton
  HapticFeedback?: {
    impactOccurred?: (style: 'light' | 'medium' | 'heavy' | 'rigid' | 'soft') => void
    notificationOccurred?: (type: 'error' | 'success' | 'warning') => void
    selectionChanged?: () => void
  }
}

interface Window {
  Telegram?: { WebApp?: TelegramWebApp }
}
