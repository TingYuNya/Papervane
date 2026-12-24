/** 小信使：带翅膀的信封。mood 决定表情，不同状态用同一个角色说话。 */
export function Mascot({ size = 120, mood = 'smile', tone = 'peach' }: { size?: number; mood?: 'smile' | 'sleep' | 'worry'; tone?: 'peach' | 'egg' | 'mint' | 'sakura' | 'matcha' }) {
  const ink = 'var(--ink)'
  const wing = `var(--${tone}-2)`
  const pen = { fill: 'none', stroke: ink, strokeWidth: 3, strokeLinecap: 'round', strokeLinejoin: 'round' } as const
  return (
    <svg className="mascot" data-mood={mood} viewBox="-4 6 128 86" width={size} aria-hidden="true" focusable="false">
      <path className="wing wing-l" d="M24 50C10 36 0 46 9 55 0 58 6 70 24 66Z" {...pen} fill={wing} />
      <path className="wing wing-r" d="M96 50c14-14 24-4 15 5 9 3 3 15-15 11Z" {...pen} fill={wing} />
      <rect x="27" y="27" width="74" height="56" rx="20" fill={wing} />
      <rect x="22" y="22" width="76" height="56" rx="20" fill="#fff" stroke={ink} strokeWidth="3" />
      <path d="M28 31c12 14 22 19 32 19s20-5 32-19" {...pen} />
      {mood === 'sleep' ? (
        <path d="M41 60c2.500 2.500 5.500 2.500 8 0M71 60c2.500 2.500 5.500 2.500 8 0" {...pen} strokeWidth="2.400" />
      ) : (
        <g className="eyes" fill={ink}>
          <circle cx="45" cy="60" r="3.200" />
          <circle cx="75" cy="60" r="3.200" />
        </g>
      )}
      <ellipse cx="37" cy="67" rx="5" ry="3" fill="var(--sakura-2)" />
      <ellipse cx="83" cy="67" rx="5" ry="3" fill="var(--sakura-2)" />
      <path d={mood === 'worry' ? 'M56 67c2.500-3 5.500-3 8 0' : 'M56 63c1.500 3 3 3 4 0 1 3 2.500 3 4 0'} {...pen} strokeWidth="2.400" />
    </svg>
  )
}
