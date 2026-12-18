# --web：网页正文抽取 + 最小许可提示

## 做什么

- 对 `platform=web/docs` 的已选来源抓公开 HTML；
- 用 stdlib `html.parser` 提取 title / meta description / 正文 / 短引用；
- 自动跳过 `<nav>` / `<header>` / `<footer>` / `<aside>` / `<form>` / `aria-hidden="true"` / Cookie 横幅等样板区域，按块级标签与表格行列分隔输出；引文生成优先取 `<main>` / `<article>`，引用核验（`verify_text`）检查全部有效正文块（范围被截断时返回 `unknown`），并禁止跨标题、跨段落拼接引文通过核验；
- 三个例外：`<main>` / `<article>` 内的 `<aside>` 提示框与文章自带 `<header>` 保留在核验正文里，但在任何页面结构下都不自动选作引文（`quote_text` 不含它们），且各自成块、不能跨区拼句；只有当 `<form>` 之外一个字正文都没有时，才重读页面，并且只放开自身不含可见控件的 `<form>`（控件指 input〔hidden/button/reset 除外〕、textarea、select、label、button〔type=button/reset 除外〕；控件放在表单的页眉页脚里、或在表单外用 `form="id"` 关联，都算这个表单的；唯一例外是表单内部的页眉/页脚/导航/侧栏里的站内搜索小组件：该区域（含嵌套在里面的区域）的输入项全是搜索框时，搜索框和旁边的按钮都不计；区域任何一层里有邮箱等业务输入项，其余控件照常计入表单。搜索框不在表单内部的这类区域里（包在表单外面的区域不算）时，就是该表单的普通控件。区域按真实标签名配对：`</header>` 会连同里面没关的 `<nav>` 一起关闭，多余的 `</nav>` 什么都不关，只有 `</form>` 能结束表单。搜索框只认自由文本输入框，`type="email"` 等明确类型永远不算，`research` 这类词不算 search）。已知限制：文档正文里没写 type 的 `<button>`（HTML 默认是提交按钮，例如“打印”）会让整页不被读取；控件由脚本后加、静态 HTML 里没有的表单无法识别。放开的 `<form>` 把它当普通容器（其中的导航、页脚、Cookie 横幅照样跳过）；订阅、搜索、联系表单都有控件，按静态 HTML 判定为样板，不贡献引文或覆盖项；`<br>` 只当句内换行（按一个空格），不算分段；被跳过的块和提示框把前后的裸文字断成两块，不能越过它拼成一句；页面只有提示框时不拿 meta description 当引文；
- 全页仅含导航菜单或 CTA 样板文字时，不回退原文也不触发 `docs`，保持空引文与 `metadata`；
- 从完整页面文本（含 `<footer>`）里做最小许可提示：MIT、Apache-2.0、GPL、AGPL、LGPL、MPL、BSD、Unlicense、CC0、proprietary；
- 拦截 PDF（`application/pdf` / `%PDF-`）与二进制响应，保留 `access_status=public` 并标记 `web_extract_status=unsupported_format`，提示人工阅读或改用 HTML 文档页；
- `radar draft` 网页自动推断 `covers` 仅读取去噪后的有效正文（不含 `<title>`），同时保留用户显式 `--covers`；
- 更新 `quotes`、`quote_verified`（归一化子串校验）、`license`、`license_status`、`web_text_chars`、`last_seen`；
- 默认不读 robots；加 `--respect-robots` 才检查。

```bash
python3 -m radar run --pack packs/weak-current/pack.json \
  --seeds seeds/weak-current.json --title "弱电管理系统" \
  --out runs/web-demo --web --web-limit 5 --respect-robots
```

需要本机有 `curl`；没有会在启动时直接报错，不会逐条伪装成 `web_error`。

## 不做什么

- 不执行 JS，不处理登录/付费/验证码；
- 不解析 PDF/图片（OCR 后续）；
- 许可识别是**提示**，不是法律结论；只认强信号（完整首句 / `licensed under` / `/license`），弱提及保持 `needs_review`；
- 不因为抓到正文就自动把来源升级成 `strong`；单源上限仍生效；
- 非 2xx 不写 200：404→`deleted`，401→`login_required`，403→`blocked`，并写 `web_error`。

## 失败处理

抓取失败保留原来源，写 `web_error` 并进 warning；不把失败当“0 结果”。
