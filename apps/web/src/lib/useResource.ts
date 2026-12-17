import { useCallback, useEffect, useState } from 'react'

export function useResource<T>(load: () => Promise<T>) {
  const [data, setData] = useState<T | null>(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [revision, setRevision] = useState(0)
  const reload = useCallback(() => {
    setLoading(true)
    setError('')
    setRevision((value) => value + 1)
  }, [])

  useEffect(() => {
    let active = true
    void load().then((result) => {
      if (active) { setData(result); setError(''); setLoading(false) }
    }).catch((reason: unknown) => {
      if (active) { setError(reason instanceof Error ? reason.message : '读取失败，请重试'); setLoading(false) }
    })
    return () => { active = false }
  }, [load, revision])

  return { data, setData, error, loading, reload }
}
