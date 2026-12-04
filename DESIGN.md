# DESIGN.md - Plataforma de Marketing SMS

## Design Tokens

### Color Palette
- Primary Blue: #2563EB (botones principales, enlaces activos, indicadores de estado)
- Primary Hover: #1D4ED8
- Light Blue BG: #EFF6FF (fondos de secciones seleccionadas, badges informativos)
- Surface White: #FFFFFF (tarjetas, modales, inputs)
- Border: #E2E8F0 (bordes de tarjetas, inputs, tablas)
- Text Primary: #1E293B (titulos, contenido principal)
- Text Secondary: #64748B (labels, texto auxiliar, timestamps)
- Success: #10B981 (estado exitoso, confirmaciones)
- Danger: #EF4444 (errores, eliminaciones, estados fallidos)
- Warning: #F59E0B (alertas, estados pendientes)

### Typography
- Font Family: 'Inter', system-ui, sans-serif
- Headings: 600 weight, tight tracking
- Body: 400 weight, 14px base, 1.5 line-height
- Small/Caption: 12px, 500 weight

### Spacing & Layout
- Sidebar width: 260px (desktop), collapsed to icons on mobile
- Content padding: 24px
- Card border-radius: 12px
- Input border-radius: 8px
- Button border-radius: 8px
- Card shadow: 0 1px 3px rgba(0,0,0,0.08)

### Motion
- Transitions: 150ms ease for hover/focus states
- Modal enter: fade + slight scale up
- Page transitions: subtle fade

## Layout
- Fixed left sidebar with navigation
- Top bar with user info and logout
- Main content area with cards/tables
- Responsive: sidebar collapses to hamburger menu on mobile

## Component Patterns
- Tables: striped rows, hover highlight, sticky header
- Forms: floating labels or top-aligned labels, clear validation states
- Modals: centered overlay with backdrop blur
- Toast notifications: top-right, auto-dismiss after 3s
- Badges: rounded pill shape for status indicators

## Design Constraints (No-Go)
- No gradients on buttons (flat colors only)
- No drop shadows heavier than card level
- No neon/saturated accent colors
- No decorative illustrations (use icons only)

## Public Landing (Pagoserve.com 公开落地页)
- 定位：对外品牌展示页，无需登录即可访问；承载「品牌信任 + 能力概览 + 登录入口」三件事
- 语言：西语（与平台 UI 一致，面向拉美客户群：México/Colombia/Perú）
- 布局：单页导航（logo+「Entrar」按钮）→ Hero（平台定位一句话 + 主 CTA）→ 6 张能力卡片（SMS / Llamadas / Correos / Enlaces de pago / Equipos / Reportes）→ 数据横幅（>10,000 SMS diarios、México-Colombia-Perú、Equipos ilimitados）→ 底部 CTA → Footer
- 视觉：沿用平台蓝白体系（#2563EB 主色、#EFF6FF 浅蓝底、白卡、12px 圆角）、Inter 字体、图标仅用线性 SVG；Hero 用浅蓝渐变底（仅背景允许，按钮仍 flat），无装饰插画
- 动效：仅在 Hero 与 CTA 上做轻量 hover 过渡（150ms ease），不做滚动动画，保证移动端流畅
- 禁忌：不在落地页放登录表单、不放隐私外露数据；避免「科技蓝+渐变按钮」的模板化 SaaS 首页感——用「发件动作」类图标（纸飞机/电话/信封/链接）强化收款沟通场景而不是抽象几何
