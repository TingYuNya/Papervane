# Papervane 网页

给 Papervane 使用者的可选管理界面，在手机、Telegram 小程序和电脑浏览器里查看转发、处理记录。不装它，也能在机器人私聊里完成全部操作。

> 开发中，配合 [Rust 后端](../server/README.md) 使用。旧版网页在 `apps/web`，两者互不影响。

## 本机试用

用的是假数据，不联网，也不需要账号。需要 Node.js 22.12 以上和 Rust 1.91 以上。

1. 在本目录执行 `npm ci`，再执行 `npm run build`。
2. 到 `server` 目录执行 `cargo run -- demo web ../web/dist`。
3. 用浏览器打开屏幕上给出的网址。

## 页面

| 标签 | 能做什么 |
| --- | --- |
| 转发 | 今天送达多少、开关和修改每条转发、三步新建 |
| 记录 | 按状态筛选、搜索、核对结果不明的消息 |
| 连接 | X 账号与频道 |
| 我的 | 切换空间、空间设置、退出 |

## 结构

| 目录 | 负责什么 |
| --- | --- |
| `src/app` | 登录后的外壳：屏幕栈、返回、标签栏、数据读取、写操作保护 |
| `src/ui` | 按钮、开关、列表、面板等基础组件 |
| `src/screens` | 各个页面 |
| `src/lib` | 接口与文字格式 |
| `src/styles` | 色板、组件、外壳与页面样式 |

设计规则见 [DESIGN.md](DESIGN.md)。

## 检查

```
npm run lint
npm test
npm run build
```

界面文案有增减时，重新运行 `scripts/subset-font.py` 裁剪圆体字库。

## 字体与图标

- 圆体：[寒蝉圆黑体](https://github.com/Warren2060/ChillRound)，SIL OFL 1.1。只裁剪了界面用字，并按许可要求改名。
- 数字与英文：[Nunito](https://github.com/googlefonts/nunito)，SIL OFL 1.1。
- 图标：[MingCute](https://github.com/Richard9394/MingCute)，Apache 2.0。

许可全文在 `public/fonts` 与 `public/licenses`。
