import type { SVGProps } from 'react'

const base = (p: SVGProps<SVGSVGElement>) => ({ width: 18, height: 18, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', strokeWidth: 1.8, strokeLinecap: 'round' as const, strokeLinejoin: 'round' as const, 'aria-hidden': true, focusable: false, ...p })

export const MenuIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><rect x="3.5" y="4.5" width="17" height="15" rx="3" /><path d="M9.5 4.5v15" /></svg>
export const PlusIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><path d="M12 5v14M5 12h14" /></svg>
export const SendIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><path d="M12 19V5M5 12l7-7 7 7" /></svg>
export const StopIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)} fill="currentColor" stroke="none"><rect x="6" y="6" width="12" height="12" rx="2" /></svg>
export const DotsIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)} fill="currentColor" stroke="none"><circle cx="5" cy="12" r="1.7" /><circle cx="12" cy="12" r="1.7" /><circle cx="19" cy="12" r="1.7" /></svg>
export const ChevronIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><path d="m9 6 6 6-6 6" /></svg>
export const CloseIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><path d="M6 6l12 12M18 6 6 18" /></svg>
export const ArrowDownIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><path d="M12 5v14M5 12l7 7 7-7" /></svg>
export const SettingsIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><circle cx="12" cy="12" r="3" /><path d="M12 1v2M12 21v2M4.2 4.2l1.4 1.4M18.4 18.4l1.4 1.4M1 12h2M21 12h2M4.2 19.8l1.4-1.4M18.4 5.6l1.4-1.4" /></svg>
export const CheckIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><path d="m5 12.5 4.5 4.5L19 7" /></svg>
export const ComposeIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><path d="M19.5 12.5V17a3 3 0 0 1-3 3h-9a3 3 0 0 1-3-3V8a3 3 0 0 1 3-3H12" /><path d="m10 14 .6-2.9 7.9-7.9a1.7 1.7 0 0 1 2.4 2.4L13 13.4 10 14Z" /></svg>
export const SearchIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><circle cx="11" cy="11" r="6.5" /><path d="m16 16 4 4" /></svg>
export const FolderIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><path d="M3.5 7.5A2.5 2.5 0 0 1 6 5h3.2c.6 0 1.2.3 1.6.8L12 7.2h6a2.5 2.5 0 0 1 2.5 2.5v6.8A2.5 2.5 0 0 1 18 19H6a2.5 2.5 0 0 1-2.5-2.5v-9Z" /></svg>
export const FileIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><path d="M13.5 3.5H7.5A2.5 2.5 0 0 0 5 6v12a2.5 2.5 0 0 0 2.5 2.5h9A2.5 2.5 0 0 0 19 18V9l-5.5-5.5Z" /><path d="M13.5 3.5V9H19" />{p.children}</svg>
export const DownloadIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><path d="M12 4v11M7.5 11 12 15.5 16.5 11M5 19.5h14" /></svg>
export const RefreshIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><path d="M19.5 12a7.5 7.5 0 1 1-2.3-5.4L19.5 9M19.5 4.5V9H15" /></svg>
export const CopyIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><rect x="8.5" y="8.5" width="11" height="11" rx="2.5" /><path d="M15.5 8.5V7A2.5 2.5 0 0 0 13 4.5H7A2.5 2.5 0 0 0 4.5 7v6A2.5 2.5 0 0 0 7 15.5h1.5" /></svg>
export const TerminalIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><rect x="3.5" y="4.5" width="17" height="15" rx="3" /><path d="m7.5 9.5 3 2.5-3 2.5M13 15h3.5" /></svg>
export const GlobeIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><circle cx="12" cy="12" r="8.5" /><path d="M3.5 12h17M12 3.5c2.4 2.4 3.5 5.2 3.5 8.5s-1.1 6.1-3.5 8.5c-2.4-2.4-3.5-5.2-3.5-8.5S9.6 5.9 12 3.5Z" /></svg>
export const PencilIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><path d="m4.5 19.5 1-4.3L16.2 4.5a2 2 0 0 1 2.8 0l.5.5a2 2 0 0 1 0 2.8L8.8 18.5l-4.3 1Z" /></svg>
export const ToolIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><path d="M14.5 6.5a4 4 0 0 1 5-3.9l-2.3 2.7.4 2.1 2.1.4 2.3-1.3a4 4 0 0 1-5.5 4.3l-7.7 7.7a2 2 0 0 1-2.9-2.9l7.7-7.7a4 4 0 0 1 .9-1.4Z" transform="translate(-1.5 1)" /></svg>
export const ListIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><path d="m4 6.5 1.3 1.3L7.8 5.3M4 13l1.3 1.3 2.5-2.5M11.5 6.5h8.5M11.5 13h8.5M4.5 19h15.5" /></svg>
export const BackIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><path d="M19 12H5M11 6l-6 6 6 6" /></svg>
export const EyeIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><path d="M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12Z" /><circle cx="12" cy="12" r="2.8" /></svg>
export const MonitorIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><rect x="3.5" y="4.5" width="17" height="11.5" rx="2.5" /><path d="M9 20h6M12 16v4" /></svg>
export const ChipIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><rect x="6.5" y="6.5" width="11" height="11" rx="2.5" /><path d="M10 3.5v3M14 3.5v3M10 17.5v3M14 17.5v3M3.5 10h3M3.5 14h3M17.5 10h3M17.5 14h3" /></svg>
export const LockIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><rect x="5.5" y="10.5" width="13" height="9.5" rx="2.5" /><path d="M8.5 10.5V8a3.5 3.5 0 0 1 7 0v2.5" /></svg>
export const OpenIcon = (p: SVGProps<SVGSVGElement>) => <svg {...base(p)}><path d="M13.5 5H19v5.5M19 5l-8 8M17 14v3a2.5 2.5 0 0 1-2.5 2.5h-8A2.5 2.5 0 0 1 4 17V9.5A2.5 2.5 0 0 1 6.5 7h3" /></svg>
