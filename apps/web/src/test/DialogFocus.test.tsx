import { useRef, useState } from 'react'
import { fireEvent, render, screen } from '@testing-library/react'
import { expect, it } from 'vitest'
import { useDialogFocus } from '../lib/useDialogFocus'

function Fixture({ empty = false }: { empty?: boolean }) {
  const [open, setOpen] = useState(false)
  const dialog = useRef<HTMLElement>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  useDialogFocus(open, dialog, () => setOpen(false), trigger)
  return <><button ref={trigger} onClick={() => setOpen(true)}>打开</button>{open && <section ref={dialog} role="dialog" tabIndex={-1}>{!empty && <><input aria-label="确认" type="checkbox" /><button disabled>不可用</button><fieldset disabled><input aria-label="继承禁用" type="checkbox" /><button>继承禁用按钮</button></fieldset><button data-autofocus>取消</button><a href="#target">详情</a></>}</section>}</>
}
it('显式处理每次 Tab/ShiftTab，保留DOM顺序并跳过直接和fieldset继承禁用项', () => {
  render(<Fixture />)
  fireEvent.click(screen.getByText('打开'))
  const cancel = screen.getByRole('button', { name: '取消' })
  const checkbox = screen.getByRole('checkbox', { name: '确认' })
  const link = screen.getByRole('link')
  expect(cancel).toHaveFocus()
  expect(screen.getByRole('checkbox', { name: '继承禁用' })).toBeDisabled()
  expect(screen.getByRole('button', { name: '继承禁用按钮' })).toBeDisabled()
  expect(fireEvent.keyDown(document, { key: 'Tab' })).toBe(false)
  expect(link).toHaveFocus()
  fireEvent.keyDown(document, { key: 'Tab' })
  expect(checkbox).toHaveFocus()
  fireEvent.keyDown(document, { key: 'Tab' })
  expect(cancel).toHaveFocus()
  fireEvent.keyDown(document, { key: 'Tab', shiftKey: true })
  expect(checkbox).toHaveFocus()
  fireEvent.keyDown(document, { key: 'Tab', shiftKey: true })
  expect(link).toHaveFocus()
  fireEvent.keyDown(document, { key: 'Tab', shiftKey: true })
  expect(cancel).toHaveFocus()
})
it('点击未聚焦触发按钮也可在 Escape 后显式恢复到它', () => {
  render(<Fixture />)
  const trigger = screen.getByText('打开')
  expect(trigger).not.toHaveFocus()
  fireEvent.click(trigger)
  fireEvent.keyDown(document, { key: 'Escape' })
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  expect(trigger).toHaveFocus()
})
it('没有可聚焦控件时将焦点保留在对话框', () => {
  render(<Fixture empty />)
  fireEvent.click(screen.getByText('打开'))
  expect(screen.getByRole('dialog')).toHaveFocus()
  fireEvent.keyDown(document, { key: 'Tab' })
  expect(screen.getByRole('dialog')).toHaveFocus()
  fireEvent.keyDown(document, { key: 'Tab', shiftKey: true })
  expect(screen.getByRole('dialog')).toHaveFocus()
})
