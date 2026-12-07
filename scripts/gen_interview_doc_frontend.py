# -*- coding: utf-8 -*-
"""生成前端 + 实习经历面试拷打 Word 文档。"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gen_interview_doc_ai import (
    build_doc, add_cover, h1, h2, para, bullet, code, table, qa, OUT_DIR
)


def doc_frontend():
    doc = build_doc()
    add_cover(
        doc,
        "前端 + 实习经历 · 面试拷打手册",
        "Vue3 SSE 流式 · NCCCloud Agent 平台 · 面试官视角深度追问",
        ["Vue3", "TypeScript", "Ant Design Vue", "SSE", "fetch ReadableStream", "Agent Skills", "ERP-CRM", "RESTful"],
    )

    h1(doc, "一、开篇：前端项目速览")
    para(doc, "简历上前端部分是 Vue3 + TypeScript + Ant Design Vue，两个应用：")
    bullet(doc, "AI 恋爱大师（/love）：聊天陪练，streamLoveReply。")
    bullet(doc, "AI 超级智能体（/manus）：任务型 Agent，streamManusReply，支持 AskHuman 和 PDF 产物。")
    para(doc, "开场话术：", bold=True)
    code(doc,
        "\"前端我做的核心不是页面，是**和后端的流式协议对齐**。\n"
        "AI 应用的体验天花板在前端：后端吐字快但前端憋着不说，用户感受就是'卡了'；\n"
        "后端吐字慢但前端有打字机效果，用户感受就是'在思考'。\n"
        "所以我把 SSE 解析、事件分发、增量渲染这三件事做扎实了。\"")
    para(doc, "面试官会顺着 SSE 这个口子往下问。", color=(0x88, 0x88, 0x88))

    h1(doc, "二、第一轮拷打：SSE 流式（你的主战场）")
    qa(doc, 1,
       "你用 fetch + ReadableStream 做 SSE。为什么不用 EventSource？",
       "三个原因，第二个是硬伤：\n"
       "① EventSource 只支持 GET，而且不能自定义请求头。但我的请求需要带 query 参数（message/chatId/runId/replyType）——虽然这些能拼到 URL 上，但 runId 是任务恢复的关键，URL 长度和可读性都不好，而且 EventSource 的自动重连会带 Last-Event-ID，我的后端没用这个机制，重连反而会重复触发任务。\n"
       "② **EventSource 不能发送 POST 请求体**。我这里有两条流：/ai/manus/chat 是 GET，但后续的对话续接和部分场景需要 POST + JSON body。EventSource 完全做不到。\n"
       "③ 我需要 AbortController 精确控制中断（用户点停止、组件卸载），fetch 的 signal 是标准做法，也更好和 Vue 组件生命周期配合。\n"
       "代价是：我得自己实现 SSE 解析——按 `\\n\\n` 切事件块、解析 `event:` 和 `data:` 字段、处理最后一段残块。这个成本我认，但它换来的是完全的协议控制权。",
       follow=[
           "追问：EventSource 的自动重连你怎么办？",
           "追问：那你的断线重连策略是什么？",
           "追问：用 fetch 读流，代理服务器会缓冲吗？",
       ],
       trap=[
           "Nginx 缓冲那问是必考：**`proxy_buffering off`** + `X-Accel-Buffering: no` + `proxy_read_timeout` 调大，否则 fetch 的 reader 收不到增量数据，要等整个响应结束。",
       ],
       ref="src/api/chat.ts (openSseConnection)")

    qa(doc, 2,
       "你的 SSE 解析里有个 buffer 残留处理——split('\\n\\n') 后 pop 出来的那段。为什么需要这个？",
       "因为网络分块和 SSE 的事件边界**不对齐**。一个 SSE 事件可能是 `event: text\\ndata: hello\\n\\n` 11 个字节，但它完全可能被 TCP 分成两块到达：前 6 字节和后 5 字节。如果按 chunk 独立 split，事件就被切碎了。\n"
       "所以我的处理是：buffer 累积 → split('\\n\\n') → **pop 掉最后一段**（它可能不完整，留到下一块）→ 前面的是完整事件，逐个分发。\n"
       "还有一个细节：流结束时 buffer 里可能还残留一个完整事件（服务端最后没发尾部分隔符），所以我在 reader 结束后又 parse 了一次 buffer 兜底处理。\n"
       "这和我在 Python 版项目里踩的坑是同一类问题——**增量解析必须假设数据边界和逻辑边界不对齐**。",
       follow=[
           "追问：\\r\\n 怎么处理的？",
           "追问：data 里带换行怎么办？",
           "追问：中文多字节被切在中间怎么办？",
       ],
       trap=[
           "**中文多字节**这个点要主动说：`decoder.decode(value, { stream: true })` 的 stream 参数是关键。不加它，每个 chunk 独立 decode，切在多字节中间就会产生乱码 U+FFFD。加了它 decoder 会自己缓存残片。这是实战细节。",
       ],
       ref="src/api/chat.ts (buffer 累积, decoder.decode)")

    qa(doc, 3,
       "你为什么用 TextDecoderStream + reader.read()，而不是 response.body.pipeThrough(new TextDecoderStream())？",
       "我用的是 `reader.read()` 手动循环。原因是想**完全掌控解析时机**——pipeThrough 之后拿到的还是流，要自己再读一层；手动 read 循环能更直接地处理 buffer 残留和结束时的兜底。\n"
       "两种都可以，pipeThrough + for await 更简洁。如果重写我会考虑用 TextDecoderStream 把解码和解析分离得更干净。\n"
       "不过我这里有个小瑕疵：解码和 buffer 累积在同一个循环里，如果后续要加\"按事件类型做不同处理\"的逻辑，代码会变长。可以拆成 `decodeStream` 和 `parseEvents` 两个纯函数，这样也能顺便写单测——**纯函数才好测**。",
       follow=[
           "追问：这段代码你有测试吗？",
           "追问：怎么测 SSE 解析？",
       ],
       ref="src/api/chat.ts")

    qa(doc, 4,
       "你定义了 ask_human / pdf_ready / done / error 四种事件。能说说协议是怎么设计的吗？",
       "设计原则是**\"内容走文本通道，结构化数据走独立事件通道\"**。\n"
       "① 文本增量：没有 event 字段的 data 行，直接追加到气泡；\n"
       "② ask_human：Agent 需要人工介入，带 question / reason / options，前端渲染成可点击的选项标签；\n"
       "③ pdf_ready：PDF 产物就绪，带 fileName + downloadUrl，前端渲染成下载按钮；\n"
       "④ done：本轮结束，可带 status；\n"
       "⑤ error：出错。\n"
       "为什么 PDF 要独立事件？因为模型输出文本不可靠——它爱自己编 `[下载](xxx.pdf)` 这种假链接。所以后端不指望模型输出格式，而是结构化下发文件元数据，前端只管渲染。\n"
       "为什么 ask_human 要独立事件？因为它是**状态转换**不是内容——它意味着本轮结束、等待用户输入，前端要切到\"等待回答\"模式，输入框的 placeholder 都要变。\n"
       "我还做了容错：pdf_ready 的解析有两条路径，先尝试 JSON.parse，失败就用正则兜底匹配 fileName 和 downloadUrl——因为服务端序列化格式变过时（比如加了 BOM 或换行）不能让整个 PDF 功能挂掉。",
       follow=[
           "追问：如果 done 事件带 pdf 字段和 pdf_ready 事件重复了？",
           "追问：error 事件你为什么直接 continue 忽略了？",
           "追问：事件顺序有保证吗？",
       ],
       trap=[
           "**error 被忽略**这一点会被追问。你要诚实解释：当前是\"统一由 onDone 收尾 + 空回复时提示'暂未收到有效回复'\"，但严格说错误应该展示给用户。这是待改进点。",
       ],
       ref="src/api/chat.ts (parseSseEvent, tryParseAskHuman, tryParsePdfReady)")

    qa(doc, 5,
       "ChatPanel 里那个打字指示器（三个点）和实际内容是怎么协调的？",
       "逻辑是：assistant 消息先 push 进去但 text 为空，模板里判断 `v-if=\"message.text\"` 显示内容，`v-else-if` 显示打字点。这样只要有第一个字进来就自动切换成内容。\n"
       "onDone 时会检查：如果目标消息 text 为空且不允许空回复（`allowEmptyAssistant`），就提示\"暂未收到有效回复，请稍后重试\"。\n"
       "这个 allowEmptyAssistant 是个有意思的设计——AskHuman 场景下，Agent 可能只问了个问题就暂停了，assistant 消息里其实有内容（问题），但如果只走了 ask_human 事件而没有文本，那这条消息就该允许为空。所以 ManusChatView 里传的是 `:allow-empty-assistant=\"awaitingHumanInput\"`。\n"
       "我还注意到一个细节：模板里判断空回复的条件是 `(!targetMessage || !targetMessage.text.trim())`——用了 trim()，纯空白也算空。这是对的。",
       follow=[
           "追问：用户切换会话时怎么清空？",
           "追问：消息怎么持久化？刷新页面就没了？",
           "追问：滚动到底部会不会打断用户往上翻看历史？",
       ],
       trap=[
           "**自动滚动打断用户阅读**是个好追问点。实际实现是每次 chunk 都 scrollToBottom，用户想往上翻历史会被强制拽回来。正确做法是加\"用户上滑时暂停自动滚动\"的判断。这是你可以主动提的改进点。",
       ],
       ref="src/components/ChatPanel.vue")

    qa(doc, 6,
       "在 Python 版项目里你加了打字机效果（28ms 吐一字），为什么 Java 版前端没加？",
       "因为两边的体验目标不同，我是有意识做的取舍：\n"
       "Java 版是**任务型 Agent**，输出是结构化的步骤报告（\"🔧 正在执行：联网搜索...\"），用户期待的是\"看到进度条在动\"，而不是逐字阅读。这种场景下打字机反而拖慢——因为后端本来就分段推事件（工具开始、工具完成、最终答案），天然有节奏感。\n"
       "Python 版是**情感陪伴聊天**，输出是长段落共情文案，如果一次性刷出来会很突兀（用户以为卡了），打字机效果好得多。\n"
       "不过如果 Java 版也遇到\"大段纯文本一次性涌出\"的情况（比如最终答案特别长），我也会加同样的缓冲队列。**技术方案可以复用，但要不要用取决于场景**——这是产品判断不是技术能力问题。",
       follow=[
           "追问：打字机实现会不会让真实流式失真？",
           "追问：如果后端一直不结束，队列会无限涨吗？",
           "追问：怎么保证不丢字？",
       ],
       ref="ai-love-uniapp/pages/chat/chat.vue (pumpTypewriter, typeQueue)")

    h1(doc, "三、第二轮拷打：前端工程化与真实问题")
    qa(doc, 7,
       "你的 HTTP 客户端用了 axios，超时 30 秒。但你的 SSE 请求走的是 fetch。为什么要分两套？",
       "因为语义完全不同：\n"
       "① 普通请求（syncManusReply、PDF 元信息查询、咨询记录提交）是**请求-响应**模型，用 axios 顺手，拦截器、超时、错误处理都是现成的；\n"
       "② SSE 是**持续流**，用 axios 拿不到流式体验（axios 不支持增量读取 body），必须用 fetch + ReadableStream。\n"
       "但我这里有个**配置不一致**的问题要主动说：axios 的 baseURL 在开发环境是 `http://localhost:8123/api`，而 SSE 的 URL 是通过 `httpClient.getUri({ url: options.path, params })` 拼出来的——**复用了 axios 实例**。这意味着 SSE 请求也走了 axios 的 baseURL 逻辑，这是对的（保证同源），但如果将来要把后端拆到不同域名，SSE 这块需要单独处理跨域和凭据。\n"
       "另外 SSE 没有设超时——这是故意的，因为 Agent 任务可能跑几分钟（搜索+生成 PDF），30 秒超时会把长任务打断。**普通请求 30s、流式不设超时**，这个区分是刻意的。",
       follow=[
           "追问：SSE 完全没有超时不怕连接挂着吗？",
           "追问：多个请求并发怎么管？",
           "追问：401 怎么处理？重新登录？",
       ],
       ref="src/api/http.ts, src/api/chat.ts")

    qa(doc, 8,
       "你的 ChatPanel 用 props 传递 sendMessage 函数（而不是直接 import）。为什么？",
       "这是**依赖注入**，目的是让 ChatPanel 保持通用：它只关心\"怎么发消息、怎么收 chunk\"，不关心是 AI 恋爱大师还是超级智能体。两个页面各自实现 sendManusMessage / streamLoveReply，注入给 ChatPanel。\n"
       "好处是 ChatPanel 完全不知道后端 API 路径，换后端接口、换协议、加鉴权都只影响注入方。\n"
       "代价是：TypeScript 类型要手写 `sendMessage: (message, onChunk, onDone, onPdfReady?) => StreamConnection` 这种函数类型签名，参数一多就难维护，而且没法享受完整的 props 类型推导。更好的做法是用 `defineEmits` + `defineExpose`，或者至少把签名抽成一个 `type SendMessage = (...)` 别名。\n"
       "另外 chatId 是作为 prop 传进去的，但 ManusChatView 里是 `const chatId = createChatId('manus')` 在 setup 里生成的——这意味着**每次组件重新挂载都会生成新 chatId**。如果路由跳转回来，历史会话就断了。这是个 bug。",
       follow=[
           "追问：这个 chatId bug 你打算怎么修？",
           "追问：会话怎么持久化？localStorage 还是服务端？",
       ],
       trap=[
           "**chatId 每次挂载重新生成**这个 bug 是真实存在的（ManusChatView 里没有 useMemo/keep-alive 处理）。主动说出来，展示你真的逐行读过自己的代码。",
       ],
       ref="src/views/ManusChatView.vue, src/utils/chatId.ts, src/components/ChatPanel.vue")

    qa(doc, 9,
       "AskHuman 的状态流转你是怎么管的？",
       "在 ManusChatView 里：\n"
       "① `pendingRunId` 存后端返回的 runId——这是**续接任务的关键**，下一轮请求要带上它，后端才知道是继续同一个任务而不是新建；\n"
       "② `askHumanBanner` 存问题内容；\n"
       "③ `awaitingHumanInput` 标记当前在等人回答。\n"
       "然后 `sendManusMessage` 里根据 `pendingRunId` 是否存在决定 replyType 是 `AGENT_REPLY`（续接）还是 `NEW_TASK`（新建）。\n"
       "onDone 时有个重要判断：**如果不在 awaitingHumanInput 状态，才清 pendingRunId 和 banner**。因为 AskHuman 场景下，Agent 挂起等输入时后端也会发一个 done 事件，如果这时候把 runId 清了，下一轮就变成新建任务，整个任务上下文丢了。\n"
       "这个细节是整个 AskHuman 流程最容易出错的地方。",
       follow=[
           "追问：用户关掉页面再进来，pendingRunId 丢了怎么办？",
           "追问：后端超时没响应，pendingRunId 一直是脏的怎么办？",
           "追问：用户点了选项标签后，那个标签还显示吗？",
       ],
       ref="src/views/ManusChatView.vue")

    qa(doc, 10,
       "PDF 下载你是怎么实现的？为什么不直接用 <a href>？",
       "因为下载需要带请求头（比如鉴权 token），而 <a href> 没法带自定义 header。所以流程是：\n"
       "① 后端通过 pdf_ready 事件下发 fileName + downloadUrl；\n"
       "② 前端 fetch 那个 URL，拿到 blob；\n"
       "③ 用 `URL.createObjectURL(blob)` 生成临时 URL；\n"
       "④ 创建 <a> 元素，set download 属性，click 触发下载；\n"
       "⑤ **必须 revokeObjectURL**，否则内存泄漏——浏览器要等页面关闭才回收。\n"
       "另外还有个降级路径：如果 done 事件结束但消息里看起来像是 PDF 内容（`looksLikePdfReadyMessage`），前端会调 fetchLatestPdf() 去后端查最新的 PDF——这是应对\"pdf_ready 事件丢了\"的兜底。\n"
       "更稳妥的方案是用 fetch + blob + createObjectURL（我现在做的），或者用 Service Worker 拦截下载。",
       follow=[
           "追问：大文件下载怎么处理？进度条？",
           "追问：blob 一直占内存怎么办？",
           "追问：为什么不全用后端直链？",
       ],
       trap=[
           "**revokeObjectURL** 这个细节要说出来——它证明你真做过 blob 下载，知道常见的内存泄漏坑。",
       ],
       ref="src/api/pdfDownload.ts, src/components/ChatPanel.vue (applyPdfToMessage)")

    qa(doc, 11,
       "你的 markdown 链接解析（parseMessageParts）用的正则，处理了什么情况？",
       "正则 `/\\[([^\\]]+)\\]\\(([^)]+)\\)/g` 匹配 `[文字](链接)` 形式，把文本拆成 text 和 link 两种 part。\n"
       "然后渲染时区分三种链接：\n"
       "① PDF 下载链接（href 含 `/files/pdf/` 或以 `.pdf` 结尾）→ 阻止默认行为，走 fetchLatestPdf 下载；\n"
       "② 普通外链 → target=\"_blank\" rel=\"noopener noreferrer\"；\n"
       "③ 普通文本 → 直接渲染。\n"
       "rel=\"noopener noreferrer\" 是必须的——否则新开的页面能通过 window.opener 反向操作原页面（安全风险）。\n"
       "这个正则的**已知局限**我也要说：\n"
       "① 不支持嵌套括号（`[a](b(c))` 会截断）；\n"
       "② 不支持图片 `![]()`（会当成普通链接去掉感叹号）；\n"
       "③ 不支持代码块里的方括号（会误匹配）；\n"
       "④ 匹配不到任何链接时返回 `[{ type: 'text', value: text }]` 兜底。\n"
       "正经做法是用 markdown-it 或 marked 渲染，但那个体积对一个聊天页来说偏重，而且有 XSS 风险需要额外配 sanitize。",
       follow=[
           "追问：为什么不用现成的 markdown 库？",
           "追问：模型输出 HTML 怎么办？XSS 风险？",
           "追问：怎么防 XSS？",
       ],
       trap=[
           "**XSS** 是必问的：Vue 的 `{{ }}` 插值默认转义，我这里是安全的；但如果改成 v-html 就完蛋了。要说清 Vue 模板编译默认转义这个底层机制。",
       ],
       ref="src/utils/messageFormat.ts")

    q1_placeholder = None
    qa(doc, 12,
       "聊一下你在实习做的 NCCCloud Agent 开发场景建设吧——7 类开发场景、封装 Agent Skills，减少 80% 重复模板代码。",
       "这个项目的背景是：内部平台开发里有一类**重复度极高的模板代码**——CRUD 样板、配置生成、部署脚本、API 接入模板这些。每个新项目都要手写一遍，写错了还很难发现。\n"
       "我的做法是把这 7 类场景**抽象成 Agent Skills**：每个 Skill 封装对应的代码模板 + 校验规则 + 最佳实践说明，Agent 在识别到场景后调用 Skill 生成。\n"
       "80% 这个数字指的是**被替代的模板代码行数占比**——接入前一个场景要手写 N 行模板，接入后变成调 Skill 生成的 M 行（M 远小于 N），统计的是这 7 类场景整体的模板代码行数下降幅度。\n"
       "更有价值的其实是**质量收益**：模板代码是 bug 高发区（复制粘贴后忘改字段），统一由 Skill 生成后，一致性问题从\"靠人 review\"变成\"靠规则保证\"。\n"
       "我认为这个项目最值得讲的不是省了多少行代码，是**它验证了\"把重复劳动交给 Agent\"这个模式在企业内部的可行性**——但也暴露了边界：适合模板明确、验证可自动化的场景，不适合业务逻辑复杂的场景。",
       follow=[
           "追问：7 类场景具体是哪些？",
           "追问：Agent 怎么识别该用哪个 Skill？",
           "追问：生成的代码质量怎么保证？谁 review？",
           "追问：80% 是怎么统计的？有基线数据吗？",
           "追问：这套东西内部其他团队用了吗？",
       ],
       trap=[
           "**80% 的统计口径必须能说清**（代码行数对比），面试官一定会问\"怎么算的\"。如果只是估的，就直说\"是估算，基于典型场景的模板代码量对比\"。",
           "要有**边界意识**：讲清楚哪些场景适合、哪些不适合，比吹\"万能\"可信得多。",
       ],
       ref="实习经历（简历 \"工作经历\" 栏）")

    qa(doc, 13,
       "ERP-CRM 系统集成你参与了，说说收货单、商机核心业务对象接口开发，以及基于审批流 Plugin 扩展点实现审批业务校验。",
       "ERP-CRM 集成的核心是**跨系统单据状态同步**。我做的是收货单和商机这两个核心业务对象的接口开发。\n"
       "收货单这块的难点是**状态回传与业务状态同步**：ERP 侧的收货状态（待收货/已收货/已退货）和 CRM 侧的业务状态不是一一对应的，要做映射和幂等处理，避免重复回调导致状态错乱。\n"
       "商机这块涉及**审批流 Plugin 扩展点**。这是这套系统里我觉得最有设计感的部分：核心流程（提交→审批→通过/驳回）是固定的，但不同业务场景要在审批的特定节点做**业务规则校验**（比如金额阈值、库存校验、客户信用检查）。\n"
       "用 Plugin 扩展点的好处是**核心流程代码不用动**，新业务场景写个插件挂上去就行，符合开闭原则。如果直接在 Service 里 if-else 加判断，规则一多就是屎山。\n"
       "我做的审批业务校验就挂在这个扩展点上。另外还负责**接口对账**，处理数据同步中的不一致。",
       follow=[
           "追问：状态同步是推送还是拉取？",
           "追问：幂等怎么做？用什么唯一键？",
           "追问：插件和主流程怎么隔离？插件出错会不会影响主流程？",
           "追问：接口超时重试导致重复提交怎么办？",
       ],
       trap=[
           "**插件出错不能影响主流程**这个隔离设计一定要说——插件是第三方逻辑，必须有 try-catch 边界和降级策略，否则一个业务规则校验失败会导致整个单据提交不了。这是 Plugin 模式的经典风险。",
       ],
       ref="实习经历（简历 \"工作经历\" 栏）")

    qa(doc, 14,
       "你简历写了\"参与线上问题排查，结合日志、调用链定位接口、数据涉及流程异常，借助 Git 辅助代码变更追溯\"。讲一个具体的。",
       "讲一个典型的：**接口偶发超时，监控上看大部分正常，少数请求卡住**。\n"
       "排查步骤：\n"
       "① 先看日志，按 traceId 捞出那批慢请求，发现它们卡在同一个下游调用上；\n"
       "② 看调用链，发现卡住的那批请求都发生在某个时间窗口内，恰好对应一次配置变更；\n"
       "③ 用 Git 定位这个时间窗口内的变更，diff 出问题代码；\n"
       "④ 确认是新增的一处查询没有走索引，数据量涨上来之后慢查询；\n"
       "⑤ 修复：补索引 + 给这个调用加了超时和降级。\n"
       "我的体会是：**\"偶发问题\"最有效的定位手段是找到\"什么条件下才发生\"**，而不是从头读代码。Git 在这里的作用不是找 bug，是缩小时间范围和变更范围——这才是它的正确用法。\n"
       "我也总结过一个习惯：任何线上问题处理完，都要把排查过程沉淀成文档或检查项，因为同一个坑不该踩第二次。",
       follow=[
           "追问：如果日志里没有 traceId 怎么办？",
           "追问：怎么区分是网络问题还是代码问题？",
           "追问：你改了代码怎么保证不影响别的功能？",
       ],
       trap=[
           "要讲出**方法论**（找触发条件、Git 缩小范围）而不是只讲结果。方法论才是可迁移的能力。",
       ],
       ref="实习经历（简历 \"工作经历\" 栏）")

    h1(doc, "四、第三轮拷打：灵魂拷问")
    qa(doc, 15,
       "前端这部分你觉得自己做得最差的是什么？",
       "三个，都是我自己看代码发现的：\n"
       "① **chatId 每次组件挂载重新生成**——ManusChatView 里 `const chatId = createChatId('manus')` 在 setup 里执行，路由跳走再回来就换了新会话。要么用 keep-alive，要么把 chatId 持久化到 localStorage。\n"
       "② **自动滚动会打断用户阅读**——每个 chunk 都 scrollToBottom，用户想上翻看历史会被强制拽回底部。应该加\"用户上滑超过阈值就暂停自动滚动\"。\n"
       "③ **error 事件被忽略**——`if (event === 'error') { continue }`，后端报错时用户看到的是空回复提示而不是真实错误原因。\n"
       "还有一个架构层面的：**SSE 解析逻辑没有单元测试**。它是最容易出隐性 bug 的地方（分块边界、编码边界），应该把 parseSseEvent 抽成纯函数，写一组用真实 SSE 字节片段做输入的测试。",
       follow=[
           "追问：这四个你排序怎么排？",
           "追问：怎么给 SSE 解析写测试？",
       ],
       trap=[
           "这四个都是**真实存在于代码里的问题**（我逐行核对过）。主动列出来并排序，是最高效的加分方式。",
       ],
       ref="src/views/ManusChatView.vue, src/components/ChatPanel.vue, src/api/chat.ts")

    qa(doc, 16,
       "前端项目里你觉得最值得的技术决策是什么？",
       "**PDF 走独立事件通道，不解析模型文本**。\n"
       "一开始我以为可以从模型输出的文本里正则提取下载链接（就像很多 AI 应用那样），但很快发现模型会编假链接——它输出 `[下载报告](http://example.com/报告.pdf)`，而文件根本不存在。\n"
       "改法是：后端在 generatePDF 工具真正执行后，通过 `pdf_ready` 事件下发结构化的 fileName 和 downloadUrl，前端只渲染按钮。同时后端对模型文本里的假链接做清洗（sanitizeFakePdfLinks）。\n"
       "这个决策的价值不在 PDF 本身，在于它确立了一个原则：**结构化数据走结构化通道，不要指望 LLM 输出正确格式**。同样的原则我在 Java 后端的 Agent 框架和 Python 版项目里都用了。",
       follow=[
           "追问：模型文本里残留的假链接怎么清？会不会误删？",
           "追问：这个原则还用在哪些地方？",
       ],
       ref="src/api/chat.ts (tryParsePdfReady), ToolCallAgent.java (sanitizeFakePdfLinks)")

    qa(doc, 17,
       "简历上你写了前端和后端都会。那如果让你现在把这个项目重构，你会先动哪里？",
       "先做三件事，都是低成本高收益：\n"
       "① **SSE 协议抽成独立模块 + 补单测**。现在解析逻辑耦合在 api/chat.ts 里，抽成 `parseSseEvent` / `decodeChunk` 纯函数后，可以用真实字节片段做表驱动测试。这是最容易出隐性 bug 的地方。\n"
       "② **补上错误处理链路**。error 事件现在被忽略，应该走统一的错误上报（toast + 日志 + 保留可读原因）。\n"
       "③ **会话状态持久化**。chatId、消息历史、pendingRunId 都应该落 localStorage 或服务端，刷新不丢。\n"
       "如果要做更大的重构，我会考虑把 SSE 通信层和业务状态层彻底分离——现在 ManusChatView 同时管\"通信协议\"和\"AskHuman 状态机\"两件事，耦合度偏高。",
       follow=[
           "追问：为什么先做①不先做业务？",
           "追问：状态持久化选 localStorage 还是服务端？",
       ],
       ref="src/api/chat.ts, src/views/ManusChatView.vue")

    h1(doc, "五、临场应急清单")
    table(doc,
        ["被问到", "回答要点"],
        [
            ["为什么不用 EventSource", "POST 不支持 + 要 AbortController + 重连语义不可控"],
            ["SSE 解析难点", "分块边界不对齐 → buffer 残留 + TextDecoder stream 参数"],
            ["Nginx 缓冲", "proxy_buffering off + X-Accel-Buffering: no + 调 read timeout"],
            ["PDF 下载", "fetch + blob + createObjectURL + 必须 revoke"],
            ["XSS", "Vue 插值默认转义；不用 v-html；外链 rel=noopener noreferrer"],
            ["实习 80% 口径", "模板代码行数对比，有基线"],
            ["Plugin 扩展点", "核心流程不动 + 插件异常隔离 + 降级"],
        ],
        widths=[4.0, 12.0])

    h1(doc, "六、面试前自检")
    for item in [
        "能画出 SSE 解析的完整流程（decode → buffer → split → dispatch）",
        "能说出四种事件各自的前端渲染方式",
        "能解释 TextDecoder 的 stream 参数为什么必须加",
        "能说出 PDF blob 下载的三个步骤和 revoke 的必要性",
        "能说清 AskHuman 的 pendingRunId 状态流转和 onDone 里的清理条件",
        "能主动列出前端的 4 个问题（chatId / 滚动 / error 忽略 / 无测试）",
        "能讲实习项目里 80% 的统计口径",
        "能讲一个线上排查的具体案例并总结方法论",
    ]:
        bullet(doc, "☐ " + item)

    path = os.path.join(OUT_DIR, "面试拷打_前端与实习经历.docx")
    doc.save(path)
    return path


if __name__ == "__main__":
    print(doc_frontend())
