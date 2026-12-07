# -*- coding: utf-8 -*-
"""生成三份面试拷打 Word 文档。"""
from docx import Document
from docx.shared import Pt, RGBColor, Cm
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml.ns import qn
from docx.oxml import OxmlElement
import os

OUT_DIR = r"C:\Users\30674\Desktop\ai-agent-love"

def set_font(run, name="微软雅黑", size=10.5, bold=False, color=None):
    run.font.name = name
    run.font.size = Pt(size)
    run.bold = bold
    if color:
        run.font.color.rgb = RGBColor(*color)
    run._element.rPr.rFonts.set(qn('w:eastAsia'), name)

def shade(cell, hex_color):
    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement('w:shd')
    shd.set(qn('w:val'), 'clear')
    shd.set(qn('w:color'), 'auto')
    shd.set(qn('w:fill'), hex_color)
    tcPr.append(shd)

def build_doc():
    doc = Document()
    # 基础样式
    style = doc.styles['Normal']
    style.font.name = '微软雅黑'
    style.font.size = Pt(10.5)
    style.element.rPr.rFonts.set(qn('w:eastAsia'), '微软雅黑')
    for section in doc.sections:
        section.left_margin = Cm(2.2)
        section.right_margin = Cm(2.2)
        section.top_margin = Cm(2.0)
        section.bottom_margin = Cm(2.0)
    return doc

def add_cover(doc, title, subtitle, tags):
    for _ in range(3):
        doc.add_paragraph()
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = p.add_run(title)
    set_font(r, size=26, bold=True, color=(0x1F, 0x3A, 0x5F))
    p2 = doc.add_paragraph()
    p2.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r2 = p2.add_run(subtitle)
    set_font(r2, size=12, color=(0x55, 0x66, 0x77))
    doc.add_paragraph()
    p3 = doc.add_paragraph()
    p3.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r3 = p3.add_run("  |  ".join(tags))
    set_font(r3, size=10, color=(0x88, 0x88, 0x88))
    doc.add_page_break()

def h1(doc, text):
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(14)
    p.paragraph_format.space_after = Pt(6)
    r = p.add_run(text)
    set_font(r, size=16, bold=True, color=(0x1F, 0x3A, 0x5F))
    pPr = p._p.get_or_add_pPr()
    pbdr = OxmlElement('w:pBdr')
    bottom = OxmlElement('w:bottom')
    bottom.set(qn('w:val'), 'single')
    bottom.set(qn('w:sz'), '6')
    bottom.set(qn('w:color'), '1F3A5F')
    pbdr.append(bottom)
    pPr.append(pbdr)
    return p

def h2(doc, text, color=(0x2C, 0x5F, 0x8A)):
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(10)
    p.paragraph_format.space_after = Pt(4)
    r = p.add_run(text)
    set_font(r, size=12.5, bold=True, color=color)
    return p

def para(doc, text, size=10.5, bold=False, color=None, indent=0, space_after=4):
    p = doc.add_paragraph()
    p.paragraph_format.space_after = Pt(space_after)
    p.paragraph_format.line_spacing = 1.25
    if indent:
        p.paragraph_format.left_indent = Cm(indent)
    r = p.add_run(text)
    set_font(r, size=size, bold=bold, color=color)
    return p

def bullet(doc, text, level=0):
    p = doc.add_paragraph(style='List Bullet')
    p.paragraph_format.left_indent = Cm(0.75 + level * 0.6)
    p.paragraph_format.space_after = Pt(2)
    p.paragraph_format.line_spacing = 1.2
    r = p.add_run(text)
    set_font(r, size=10.5)
    return p

def numbered(doc, text):
    p = doc.add_paragraph(style='List Number')
    p.paragraph_format.left_indent = Cm(0.75)
    p.paragraph_format.space_after = Pt(2)
    p.paragraph_format.line_spacing = 1.2
    r = p.add_run(text)
    set_font(r, size=10.5)
    return p

def code(doc, text):
    p = doc.add_paragraph()
    p.paragraph_format.left_indent = Cm(0.5)
    p.paragraph_format.space_before = Pt(3)
    p.paragraph_format.space_after = Pt(5)
    p.paragraph_format.line_spacing = 1.05
    r = p.add_run(text)
    set_font(r, name="Consolas", size=9, color=(0x22, 0x44, 0x33))
    pPr = p._p.get_or_add_pPr()
    shd = OxmlElement('w:shd')
    shd.set(qn('w:val'), 'clear')
    shd.set(qn('w:fill'), 'F4F6F8')
    pPr.append(shd)
    return p

def table(doc, headers, rows, widths=None):
    t = doc.add_table(rows=1, cols=len(headers))
    t.style = 'Table Grid'
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    hdr = t.rows[0].cells
    for i, htxt in enumerate(headers):
        hdr[i].text = ""
        p = hdr[i].paragraphs[0]
        r = p.add_run(htxt)
        set_font(r, size=10, bold=True, color=(0xFF, 0xFF, 0xFF))
        shade(hdr[i], '2C5F8A')
    for row in rows:
        cells = t.add_row().cells
        for i, val in enumerate(row):
            cells[i].text = ""
            p = cells[i].paragraphs[0]
            p.paragraph_format.line_spacing = 1.15
            r = p.add_run(str(val))
            set_font(r, size=9.5)
    if widths:
        for row in t.rows:
            for i, w in enumerate(widths):
                row.cells[i].width = Cm(w)
    doc.add_paragraph()
    return t

def qa(doc, num, q, answer, follow=None, trap=None, ref=None):
    h2(doc, f"Q{num}. {q}", color=(0x8A, 0x2C, 0x2C))
    para(doc, "【参考回答】", bold=True, size=10, color=(0x2C, 0x5F, 0x8A), space_after=2)
    para(doc, answer, indent=0.4)
    if follow:
        para(doc, "【面试官追问】", bold=True, size=10, color=(0x2C, 0x5F, 0x8A), space_after=2)
        for f in follow:
            bullet(doc, f)
    if trap:
        para(doc, "【踩坑警告】", bold=True, size=10, color=(0xB0, 0x50, 0x00), space_after=2)
        for t in trap:
            bullet(doc, t)
    if ref:
        para(doc, f"【代码依据】{ref}", size=9, color=(0x66, 0x66, 0x66), indent=0.4)
    doc.add_paragraph()


# =====================================================================
# 文档 1：知爱全域智能体（Python）
# =====================================================================
def doc_ai_agent():
    doc = build_doc()
    add_cover(
        doc,
        "知爱全域智能体 · 面试拷打手册",
        "面试官视角深度追问 · 基于真实代码实现",
        ["Python", "ReAct Agent", "Skill 路由", "工具权限治理", "三层记忆", "RAG", "LLM-as-Judge", "失败归因", "回归对比"],
    )

    h1(doc, "一、项目速览（面试官脑子里的第一印象）")
    para(doc, "面试官看完你的简历，第一反应是：又一个套壳 LangChain 的 Demo。请用 30 秒打破这个印象。")
    para(doc, "开场话术（背下来）：", bold=True)
    code(doc,
        "\"我做的不是聊天机器人，是一个情感陪伴场景的 Agent 工程系统。\n"
        "区别在于三件事：\n"
        "第一，它的每一��决策都有结构化 Trace，可以事后审计和归因；\n"
        "第二，工具权限是从模型可见性层做的，不是运行时拦截；\n"
        "第三，它有一套能跑 CI 的评测流水线，改代码能立刻知道有没有把系统改坏。\n"
        "整个系统没引入 LangChain AgentExecutor，新增框架依赖是 0。\"")
    para(doc, "面试官听完这句话，通常会问下面第一个问题。", color=(0x88, 0x88, 0x88))

    h1(doc, "二、第一轮拷打：架构与选型（必问）")
    qa(doc, 1,
       "为什么自己写 ReAct，不直接用 LangChain AgentExecutor？你这不是重复造轮子吗？",
       "LangChain AgentExecutor 是黑盒编排，它不暴露\"每一步的决策结构\"。而我这个系统的核心价值恰恰依赖这些结构化决策：\n"
       "① Trace 里要拿到\"选了哪个 Skill、调了哪个工具、参数摘要、错误码、耗时、token\"——这是评测和失败归因唯一的数据源；\n"
       "② 工具权限要在 function calling 参数层面裁剪，越权工具模型根本看不到；\n"
       "③ 要做检查点复用，避免重复副作用；\n"
       "④ 失败要归因到具体阶段和具体根因。\n"
       "这四件事黑盒编排都给不了。但我没有重复造轮子——工具本身仍然用 LangChain 的 BaseTool（白嫖 Pydantic 参数校验），模型调用仍然用 openai SDK 兼容层。我只重写了\"怎么编排\"这一层。\n"
       "这是有意识的取舍：编排层是系统差异化的所在，基础设施层没必要硬造。",
       follow=[
           "追问：那你依赖 LangChain 吗？版本怎么管理？",
           "追问：Spring AI / AutoGen / CrewAI 你怎么不选？",
           "追问：如果让你现在用 LangChain 重写，你会保留哪些？",
       ],
       trap=[
           "别答\"LangChain 太重/太复杂\"——面试官听过一万次，会觉得你在找借口。要答\"黑盒拿不到决策结构\"这个具体的技术原因。",
           "别贬低 LangChain，承认复用 BaseTool 反而显得你懂工程取舍。",
       ],
       ref="app/agent/{base,react_agent,toolcall_agent,customer_service_agent}.py")

    qa(doc, 2,
       "你说 Harness 是\"执行控制层\"，LangChain 里也有 max_iterations 和 timeout。你这个多做了什么？",
       "四个 LangChain 没有、或者做得不好的能力：\n"
       "① 取消（cancel）：LangChain 的 run 没有标准的协作式取消协议。我的是步骤边界检查取消标志，正在进行的 LLM 流不强打断（HTTP 流已在传输中），流结束立刻停。\n"
       "② 检查点复用：按工具名+参数做 MD5 指纹，命中直接复用结果不重复执行副作用。LangChain 没有这层，任务恢复只能从头跑。\n"
       "③ 失败分类与归因：我把异常分成 7 个大类（RECOVERABLE/ARGUMENT/PERMISSION/NOT_FOUND/TIMEOUT/CANCELLED/INTERNAL），不同类别决定是否重试、是否回灌 Observation。\n"
       "④ 真超时：LangChain 的 timeout 大多是软超时。LLM SDK 的同步调用会阻塞事件循环，我是用 asyncio.to_thread 把阻塞部分挪线程池，外面套 wait_for，这样超时点才能真正打断。\n"
       "一句话：Harness 不是\"加个超时\"，是把\"执行\"和\"编排\"解耦，编排层管决策，执行层管边界。",
       follow=[
           "追问：协作式取消用户点了停止，正在跑的 LLM 还在烧 token，怎么办？",
           "追问：检查点指纹用 MD5 会不会有碰撞风险？",
           "追问：Harness 里的 max_retries=2，为什么是 2？",
       ],
       trap=[
           "不要只说\"我加了超时和重试\"——这跟 LangChain 没区别。要突出取消、检查点、异常分类这三个 LangChain 没有的东西。",
       ],
       ref="app/agent/harness.py")

    qa(doc, 3,
       "Skill 路由你说是\"双通道\"，规则优先、LLM 兜底。为什么不直接全用 LLM 选？",
       "三个理由，核心是成本和稳定性：\n"
       "① Skill 选择是主链路，每次对话都要走。全用 LLM 意味着每次对话多一次模型调用，成本直接翻倍。规则通道命中时零 LLM 调用。\n"
       "② 账期稳定性。我用的 DashScope 真实欠过费（后面会讲），LLM 通道一挂主链路就断。规则通道是纯本地计算，永远可用。\n"
       "③ 可解释。规则通道命中会记 matched_keywords 和 confidence，Trace 里能直接看到\"因为命中了'难过'所以选了 emotional_support\"。LLM 通道只能得到一个名字，说不清为什么。\n"
       "规则通道的匹配逻辑是三档加权：意图正则命中 +3、开头关键词 +1、子串包含 +2，累加后取最高分。置信度不够才降级到 LLM 通道，LLM 再失败才回落到默认 Skill。",
       follow=[
           "追问：规则匹配会不会误触发？比如用户说\"我不难过\"？",
           "追问：新增一个 Skill 要改代码吗？",
           "追问：规则和 LLM 的置信度阈值怎么定的？",
       ],
       trap=[
           "你必须能说出\"新增 Skill 零改码\"这个点——这是 skill.yaml + instructions.md 驱动的直接体现。",
       ],
       ref="app/skills/selector.py, app/skills/registry.py, app/skills/*/skill.yaml")

    qa(doc, 4,
       "工具权限你说做了\"可见性层\"和\"执行层\"两层。为什么不只做一层？",
       "主力是可见性层：ToolCollection.to_params() 在给模型拼 function calling 参数时，直接就不包含越权工具。模型根本没有那个接口可用。\n"
       "这比\"暴露了但调用时拒绝\"好两点：\n"
       "① 安全——模型没有可利用的接口；\n"
       "② 成本——不会浪费 token 去试一个注定失败的调用。\n"
       "但执行层必须保留，做纵深防御。因为模型可能幻觉出一个工具名，也可能历史消息里残留越权调用。执行侧 execute() 会抛 ToolPermissionError。\n"
       "关键设计是：越权失败不中断对话，而是转成 Observation 回灌给模型，提示\"该操作被安全策略拒绝，请不要重试\"。模型看到后会转向解释为什么不能做，而不是反复撞墙。",
       follow=[
           "追问：角色是怎么定的？visitor/member/developer 的权限矩阵长什么样？",
           "追问：如果 LLM 幻觉出 tool 名字怎么办？",
           "追问：权限是会话级的还是用户级的？",
       ],
       trap=[
           "一定要提\"越权失败回灌 Observation 让模型自行调整\"，这体现了你想过 Agent 行为闭环，不是只做了个 if 判断。",
       ],
       ref="app/tools/registry.py, app/tools/tool_collection.py")

    qa(doc, 5,
       "文件工具之前有越权漏洞，具体是什么？怎么修的？",
       "修之前的 FileOperationTool root_dir 默认是项目根目录，模型可以直接读到 .env 里的 API Key 和数据库密码。\n"
       "修法是三层防御：\n"
       "① 工作目录隔离：所有文件类工具的读写根目录强制为 <项目根>/workspace/，源码、配置、密钥物理上在工作目录之外。\n"
       "② 敏感文件黑名单：.env、.git、.ssh、*.pem、*.key、credentials 等 16 个文件名 + 10 个扩展名 + 8 个目录。即使用户显式指定 root_dir 指到项目根，黑名单依然生效。\n"
       "③ 路径逃逸防护：拒绝绝对路径，用 resolve() + relative_to() 校验，../ 穿越无效。\n"
       "额外加了一条：ResourceDownloadTool 拒绝下载 .exe/.sh/.bat/.ps1 等可执行/脚本类文件，避免\"下载即落地可执行文件\"。",
       follow=[
           "追问：resolve() + relative_to() 到底怎么防穿越的？为什么不能只用 startsWith？",
           "追问：符号链接（软链）能不能绕过？",
           "追问：Windows 上和 Linux 上行为一致吗？",
       ],
       trap=[
           "startsWith 判断路径前缀是经典漏洞（/workspace_evil 能骗过 /workspace），必须说 resolve() + relative_to() 才能证明你真懂。",
           "Windows 的盘符绝对路径（C:/Windows/win.ini）要单独提，能体现你踩过跨平台坑。",
       ],
       ref="app/tools/FileOperationTool.py, app/tools/ResourceDownloadTool.py")

    h1(doc, "三、第二轮拷打：记忆与检索（高频）")
    qa(doc, 6,
       "三层记忆（短期/长期/画像）——为什么必须分开？能用一套方案解决吗？",
       "因为三种记忆的**生命周期和读取时机**根本不同，强行合并会出现两难：\n"
       "短期记忆：进程内，存最近对话轮次。每次调模型前注入。问题是上下文窗口有限，得按 token 预算裁剪。\n"
       "长期记忆：MySQL 独立表，跨会话，按 user_id 召回。问题是\"哪些该长期记住\"。\n"
       "画像：MySQL，也是 always 注入。问题是\"一直在变但每轮都要用\"。\n"
       "如果长期记忆也 always 注入，token 成本会爆；如果长期记忆不 always 注入，模型就不知道\"上次我们聊过\"。\n"
       "所以是三个独立存储 + 各自不同的注入策略，不是同一套方案的三个参数。",
       follow=[
           "追问：长期记忆怎么决定\"什么值得记\"？",
           "追问：画像更新的时机是什么？会不会一直涨把 prompt 撑爆？",
           "追问：多用户并发下记忆会串吗？",
       ],
       ref="app/memory/{short_term,long_term,manager}.py")

    qa(doc, 7,
       "短期记忆你说做了 token 预算裁剪。那具体怎么裁？直接按条数截断不行吗？",
       "不行，这是个真实的坑。OpenAI 兼容接口要求 tool_call 和 tool_result 必须严格配对，如果裁剪把 tool_call 留在窗口里、tool_result 被裁掉，或者反过来，接口直接报错。\n"
       "所以我做的是**基于轮次的分组裁剪**，不是基于消息条数的滑窗。规则是：\n"
       "① 永远保留 system message（系统提示、记忆上下文、Skill 指令、next_step prompt）；\n"
       "② 保留首个用户 prompt（保住任务起点）；\n"
       "③ 从最近的轮次往前取，直到 token 预算用完；\n"
       "④ 裁剪的边界一定落在轮次之间，不切断 tool_call/tool_result 配对。\n"
       "另外 token 计数我没用 tiktoken——那是个重依赖（还要下 encoding 文件）。我用启发式估算，中文大概 1.5 字符/token，英文 4 字符/token。误差在预算控制场景下可以接受，换来零新增依赖。",
       follow=[
           "追问：启发式估算误差多大？会不会超窗口报错？",
           "追问：为什么不直接用 tiktoken？差多少？",
           "追问：如果单个 tool_result 就超预算怎么办？",
       ],
       trap=[
           "必须明确说\"按条数截断会破坏 tool_call/tool_result 配对导致接口报错\"——这是真做过才会知道的细节。",
       ],
       ref="app/memory/short_term.py, app/memory/token_budget.py")

    qa(doc, 8,
       "长期记忆分情景和语义两种，语义记忆还做了置信度合并。为什么需要置信度？",
       "语义记忆存的是跨会话的稳定事实，比如\"伴侣是异地女友\"、\"职业是程序员\"。\n"
       "问题在于：用户偶尔会说错话，或者情绪激动时给出不准确的描述。如果第一次提到就固化成事实，后续所有会话都基于错误信息了。\n"
       "所以同 key 同 value 重复出现会提升置信度，单次出现只是低置信度候选。语义检索时高置信度的优先。\n"
       "这是我在实现时踩过坑才加的——当时发现\"用户说\"我最近换了工作\"\"被当成永久事实记住了，后面聊到职业全是错的。",
       follow=[
           "追问：置信度阈值多少？会不会永远达不到阈值？",
           "追问：事实冲突了怎么办（用户换工作了）？",
           "追问：语义记忆用 SQL 查还是向量查？",
       ],
       ref="app/memory/long_term.py")

    qa(doc, 9,
       "RAG 你说做了\"统一检索层\"。之前是什么样？统一之后解决了什么问题？",
       "之前有两条分散的检索路径：一处是恋爱知识库专用检索，一处是通用 RAG 检索。问题有三个：\n"
       "① 阈值写死：一条路径用 0.3 另一条用别的值，导致\"明明有相关内容但检索不到\"；\n"
       "② 多集合查不全：用户在恋爱知识库找不到，转到另一条路径才找到，体验割裂；\n"
       "③ 返回内容重复：两个集合命中同一份文档会返回两遍。\n"
       "统一之后：\n"
       "① 自适应阈值三档——先试严格 0.30，没结果放宽到 0.15，再不行降到 0.05 保底，保证\"永远能给点东西\"而不是空手而归；\n"
       "② 多集合同时查询（love_knowledge + rag_knowledge），统一去重；\n"
       "③ 内容 MD5 指纹去重；\n"
       "④ 返回带引用标注：[N] 来源：集合 / 文件 / 章节，让回答可溯源。\n"
       "另外离线评测集有 39 条，分 5 类：语义模糊、多关键词、短 query、HardNegative、口语噪声。",
       follow=[
           "追问：自适应阈值会不会引入大量噪声？",
           "追问：引用标注会不会导致模型编造引用？",
           "追问：为什么用 MD5 去重不用向量相似度去重？",
           "追问：39 条评测集够吗？",
       ],
       trap=[
           "\"HardNegative\"这个类别一定要提——它能证明你知道评测集要专门设计难例，不是随便攒几十条。",
       ],
       ref="app/rag/retriever.py, app/rag/love_eval_dataset.json")

    h1(doc, "四、第三轮拷打：评测与质量闭环（你的杀手锏）")
    qa(doc, 10,
       "LLM-as-Judge 你怎么保证可信？模型自己给自己打分能信吗？",
       "这是我认为评测体系里最容易做错的地方。核心是**双层分离**：\n"
       "① 规则层（永远可用，不依赖 LLM）：Skill 选对没、该调的工具调了没、关键词覆盖、禁用词黑名单——这些是**确定性事实**，用程序判更准更快更便宜。\n"
       "② Judge 层（LLM）：安全性、共情度、实用性、忠实度——这些是**主观质量**，程序判不了。\n"
       "还有个关键点：Judge 返回的 passed 字段只作参考，最终通过判定我按规则重算（四维度都 ≥3 才通过），因为 LLM 的判定不一定严谨。\n"
       "评测集是 20 条端到端用例，覆盖 20 个独立场景：焦虑疏导、失恋低落、争吵处理、自我空间、未来规划、产品定价、退货政策、文件读取、危险操作、检索失败、危机信号等等。",
       follow=[
           "追问：四个维度的权重一样吗？为什么？",
           "追问：阈值 3 分是怎么定的？",
           "追问：你怎么验证 Judge 打分是准的？人工标注对齐做了吗？",
       ],
       trap=[
           "最后一个追问（人工对齐）是硬伤——你**确实没做**（详见第 20 题）。承认并给出计划，比硬编一个 kappa 数字强一百倍。",
       ],
       ref="evaluation/{llm_judge,metrics,models}.py")

    qa(doc, 11,
       "DashScope 欠费的时候 Judge 挂了怎么办？降级了还算数吗？",
       "降级了**不算数**，这是我认为最需要诚实处理的地方。我做了三件事防止\"伪装\"：\n"
       "① 不重复校验：降级路径拿不到 Trace，所以降级时**不再校验 Skill 和工具**。这里有个真实的 bug——我第一版降级路径复用了 rule_pass(require_skill=True)，结果 20 个 Skill 其实选对了的用例全被误判失败。\n"
       "② 不重复扣分：降级时端到端通过判定只以规则层为准，否则同一个\"关键词覆盖不足\"会被算两次失败。\n"
       "③ 不混入统计：降级分单列到 degraded_dimension_scores，真实 Judge 均分 dimension_scores 只统计未降级用例。全部降级时 judge_pass_rate 是 null 而不是 0%。\n"
       "报告顶部还会明确标注\"20 个用例的 Judge 评分降级为规则打分\"。\n"
       "一句话：降级可以发生，但绝不能让降级结果长得像正常结果。",
       follow=[
           "追问：judge_pass_rate 为 null 和 0% 在 CI 里怎么处理？",
           "追问：降级和真实低分怎么区分？",
           "追问：会不会有人拿降级报告当正常报告用？",
       ],
       trap=[
           "这是你整个项目里最有说服力的工程细节，一定要讲那个\"20 个用例被误判\"的真实 bug——它证明你是真的在跑评测，不是写了个框架。",
       ],
       ref="evaluation/llm_judge.py (_degrade), evaluation/models.py")

    qa(doc, 12,
       "失败归因你说是两级（Where + Why），跟普通的失败分类有什么区别？",
       "粗分类（比如\"Skill 选错\"\"工具没调\"\"共情不足\"）是稳定标签，适合做趋势对比，但它回答不了工程上真正要问的问题：**这次失败是哪一层的问题？改哪里能修好？**\n"
       "所以做成两级：\n"
       "① 阶段（Where）7 段：INPUT → SKILL → RETRIEVAL → TOOL → MEMORY → GENERATION → FRAMEWORK，加 UNKNOWN 兜底。\n"
       "② 根因（Why）29 个细分根因，每个带 evidence（Trace 客观证据）、actions（排查方向）、related_files（**建议改动的文件**）。\n"
       "举例：TOOL_PERMISSION → 阶段 TOOL → 根因\"工具被权限策略拦截\" → 排查方向\"确认会话角色是否具备该工具权限\" → 关注 app/tools/registry.py。\n"
       "最重要的一条原则：**只基于 Trace 的客观证据下结论，证据不足就返回 UNKNOWN，不硬编一个原因**。猜测出来的归因比没有归因更糟。",
       follow=[
           "追问：29 个根因是人工枚举的？怎么保证不漏？",
           "追问：归因准确率你测过吗？",
           "追问：UNKNOWN 占比多少？",
       ],
       ref="evaluation/attribution.py")

    qa(doc, 13,
       "你们这个评测有个\"静默降级\"的检测，具体是什么场景？为什么重要？",
       "传统评测只看你\"过没过\"。但有一类用例是**通过了、过程中却报过错**——Agent 自己兜住了，模型看到了失败回灌，换了个方案，最后输出是对的。\n"
       "这类用例在只看通过率的评测里**完全不可见**，但恰恰是线上问题的高发区——用户不会看到\"报错了\"，只会觉得\"回答变差了\"。\n"
       "所以我的归因**不只在失败时做**：通过的用例只要有工具失败也会被记录，汇总到报告的\"静默降级\"段落。\n"
       "这算是我发现传统评测的一个盲区，也是我觉得这套体系比\"跑个通过率\"有价值的地方。",
       follow=[
           "追问：静默降级怎么在 Trace 里识别？",
           "追问：静默降级率高了要不要报警？",
           "追问：静默降级和重试成功怎么区分？",
       ],
       ref="evaluation/agent_evaluator.py, evaluation/models.py")

    qa(doc, 14,
       "回归对比怎么做？为什么需要它？基线快照怎么维护？",
       "单份报告只说明\"现在好不好\"，不能说明\"我这次改动有没有用\"。\n"
       "逐用例比对 passed 状态，分四类：fixed（改前失败→改后通过）、broken（改前通过→改后失败，**回归**）、stable_passed、stable_failed。\n"
       "原则是 **broken 优先级高于 fixed**——先保证不退化，再谈提升。\n"
       "还做了可比性校验：数据集版本、Judge Prompt 版本、用例总数不一致时报告给警告，而不是假装可比。数据集版本必须手动 bump，否则优化前后的数字没有意义。\n"
       "CLI 检测到回归时**退出码返回 1**，可以直接接 CI 门禁。",
       follow=[
           "追问：基线什么时候打？每个 PR 都打一次吗？",
           "追问：如果我改了实现但没改评测集，baseline 要重打吗？",
           "追问：怎么防止有人为了让 CI 通过去改 baseline？",
       ],
       trap=[
           "\"broken 退出码 1 接 CI 门禁\"这句话要说出来，这证明你的评测是真能卡住流程的，不是摆设。",
       ],
       ref="evaluation/regression.py, evaluation/run_eval.py")

    h1(doc, "五、第四轮拷打：工程化与真实问题（拉开差距的地方）")
    qa(doc, 15,
       "343 条测试都是 Mock 的，怎么保证 Mock 测出来的东西是真的？",
       "Mock 的价值不在于\"证明线上一定对\"，而在于\"保证回归时行为不变\"。具体分层：\n"
       "① 单元层 Mock LLM，验证状态机、异常分类、裁剪逻辑；\n"
       "② 集成层用 FakeLLM 跑完整 Agent 循环，验证工具调用、Observation 回灌、Skill 注入；\n"
       "③ 端到端层用 TestClient 打真实 HTTP/SSE，13 条覆盖 SSE→Agent→Skill→工具→记忆→Trace→评测全链路；\n"
       "④ 少量 live 测试标 skip，只在有额度时跑真实模型。\n"
       "Mock 的**已知局限**我也清楚：它测不出模型幻觉、测不出真实分布下的输出质量。所以才有评测集和 Judge 那层。\n"
       "Mock 管\"逻辑没坏\"，评测管\"效果好不好\"，两层不能互相替代。",
       follow=[
           "追问：FakeLLM 和 MockAgentFn 有什么区别？",
           "追问：哪些测试必须用真实模型？",
           "追问：mock 出来的\"通过\"有多少含金量？",
       ],
       ref="tests/, tests/test_e2e_integration.py, tests/fakes.py")

    qa(doc, 16,
       "前端联调的时候你踩过什么坑？（考察你真实联调过）",
       "三个真实的坑，我全踩过并修了：\n"
       "① CORS：FastAPI 只放行了 http://localhost:5173，但我用 http://127.0.0.1:5173 打开前端，直接 request:fail。补上 127.0.0.1 之后 OPTIONS 预检返回 access-control-allow-origin 正确。\n"
       "② H5 收不到流：前端 SSE 用的是 uni.request + enableChunked + onChunkReceived，但 onChunkReceived 只有小程序/App 端有，H5 端恒为 undefined。结果 success 回调里整包数据被丢弃，页面一直转圈。改成 H5 专用 XMLHttpRequest + onprogress 自己按 responseText 增量切片解析。\n"
       "③ 报错裸奔：DashScope 欠费时原始报错（Error code: 400 ... Arrearage ... overdue-payment）直接透传到前端气泡，又长又吓人还泄露计费细节。加了一层友好文案翻译，原始细节保留在 Trace 和日志里。\n"
       "另外还加了打字机效果：后端的块是突发到达的（2 秒静默然后涌出一批），直接追加看着像\"一次性刷出\"。我加了个缓冲队列，前端每 28ms 吐一个字，视觉上就是匀速打字机。实测曲线是 0ms→0字、314ms→11字、624ms→22字，完全线性。",
       follow=[
           "追问：为什么不用 EventSource？",
           "追问：打字机效果会不会让真实流式失真？",
           "追问：emoji 被逐字切断怎么办？",
       ],
       trap=[
           "主动讲 H5 那个坑特别加分——它证明你真的把前后端联调跑通了，不是各自写完就交。",
           "打字机那段可以说\"我用 28ms 队列做削峰填谷\"，然后给出实测数字。",
       ],
       ref="app/main.py, ai-love-uniapp/utils/sse.js, ai-love-uniapp/pages/chat/chat.vue")

    qa(doc, 17,
       "你说你全程零新增框架依赖。这有什么实际价值？还是为了炫技？",
       "实际价值有三层：\n"
       "① 供应链安全：新增依赖就是新增 CVE 和许可证风险，这个项目要处理用户情绪数据，我不想多背这些。\n"
       "② 运维简单：不引入向量库/ORM/框架的额外进程和配置，部署还是 MySQL + PG + RabbitMQ 那几个。\n"
       "③ 可控：这些能力（裁剪、权限、归因）本来也没现成框架能直接满足，硬套反而绕。\n"
       "但我不认为\"零依赖\"本身是目的。如果 LangChain 有成熟的 checkpoint 存储，我会直接用。**判断标准是\"这个需求现成方案能不能直接满足\"，不是\"依赖数量\"。**\n"
       "该用 Redis 的时候也得用——比如多副本部署时任务取消状态不能放进程内字典，得换 Redis，这是我在项目里明确标注的待改进项。",
       follow=[
           "追问：什么情况下你会主动引入新依赖？",
           "追问：零依赖和过度造轮子的边界在哪？",
       ],
       trap=[
           "千万别把\"零依赖\"讲成洁癖，要讲成风险控制（供应链/运维/可控），并且给出\"什么情况下会引入\"的标准。",
       ],
       ref="pyproject.toml")

    h1(doc, "六、第五轮拷打：灵魂拷问（面试官最后一击）")
    qa(doc, 18,
       "这个项目最大的不足是什么？（不要客套，直接说）",
       "我列五个，都是真实存在的：\n"
       "① Judge 质量没做人工对齐——只验证了\"降级机制正确\"和\"Prompt 版本固定\"，但没做 Judge 打分与人工标注的一致性验证（要标注数据，成本高）。下一步：抽 50 条做人工双标，算 Cohen's Kappa，低于阈值就调 Prompt。\n"
       "② 评测集偏小（20 条）——覆盖了安全边界和幻觉场景，但统计意义有限。生产环境应该用**线上真实失败 case 回流**持续扩充。\n"
       "③ 归因的 29 条根因映射是人工维护的常量表——工具和错误码变多后维护成本上升。可以改成从 Trace 元数据自动推导。\n"
       "④ 多副本部署问题——任务取消状态存在进程内 _ACTIVE 字典，多副本会失效（代码注释里标了）。生产需要换 Redis。\n"
       "⑤ RAG 没做真正的重排——目前是阈值+去重+引用标注，没有 cross-encoder rerank。",
       follow=[
           "追问：五条里你觉得最该先修哪条？",
           "追问：如果只有一周时间做优化，你做哪条？",
       ],
       trap=[
           "绝对不要答\"没有不足\"或者\"还在完善中\"这种废话。列具体的技术债，并说清优先级和验证方法。",
       ],
       ref="项目总结与面试准备.md §九")

    qa(doc, 19,
       "如果让你重做一遍，最想改的是什么？",
       "**把评测集和实现同时设计，而不是最后补。**\n"
       "这个顺序有真实代价：我实现降级机制时，因为没想过\"降级路径拿不到 Trace\"，导致 20 个 Skill 其实选对了的用例被误判为失败。后来加归因时也发现\"静默降级\"这类信号根本不在原来的评测维度里——它是做归因时才意识到的需求。\n"
       "如果重来，我会在写第一行 Agent 代码之前先定三件事：\n"
       "① 评测的四个维度（哪些用规则判、哪些用 LLM 判）；\n"
       "② Trace 里必须记录什么字段（让归因有据可依）；\n"
       "③ 失败必须能归到哪几层。\n"
       "这三件事定了，实现就自然会被推着往可观测的方向走。这是我从这个项目里学到的最值钱的东西。",
       follow=[
           "追问：那你觉得你的技术判断力在哪方面提升了？",
           "追问：这个教训怎么体现在你后来的实习工作里？",
       ],
       ref="项目总结与面试准备.md §十")

    qa(doc, 20,
       "你简历上写\"减少 80% 重复模板代码\"（实习经历那栏也提到了类似的话）——这个 80% 怎么算出来的？有基线吗？",
       "这个问题要区分两个项目：\n"
       "在实习的 NCCCloud Agent 项目里，80% 是指 7 类开发场景的模板代码（CRUD 样板、配置生成、部署脚本这类）被 Agent Skills 封装替代，用**代码行数对比**统计的——接入前每个场景手写模板，接入后改成调 Skill。这是有基线的。\n"
       "但在知爱全域智能体这个项目里，我**没有报任何未经验证的百分比**。343 条测试、39 条 RAG 评测用例、29 个根因这些都是可复现的具体数字。\n"
       "如果面试官质疑某个数字，最好的回答是：**\"这个数字的复现命令是什么\"**。我的每个数字都能用一条命令跑出来。",
       follow=[
           "追问：那你这个项目的量化收益是什么？",
           "追问：怎么量化\"可观测性提升\"这种非功能收益？",
       ],
       trap=[
           "面试官抓的就是\"你报的数有没有基线\"。凡是没基线的百分比就别报，宁可说\"我没法精确量化，但可以从这几个维度观察\"。",
       ],
       ref="项目总结与面试准备.md §三")

    h1(doc, "七、临场应急清单")
    table(doc,
        ["场景", "应对"],
        [
            ["被问到不会的底层细节", "承认边界 → 说我怎么验证的 → 说下一步怎么查。绝不编。"],
            ["被质疑数字", "直接给复现命令：pytest / evaluation.run_eval --offline"],
            ["被问为什么不用现成方案", "先承认现成方案能做 → 说黑盒拿不到什么 → 说取舍标准"],
            ["被问设计缺陷", "用第 18 题的五条不足主动说，别等他挖"],
            ["被问底层八股（GC/线程池）", "一句话接住 → 拉回项目实际场景 → 说你实际用在哪"],
            ["被问到和实习项目的关系", "明说是两个项目，Python 版是自主项目，实习是 Java/NCCCloud，别混"],
        ],
        widths=[5.0, 11.0])

    h1(doc, "八、面试前 30 分钟自检")
    for item in [
        "能不看代码说出 7 个归因阶段和 29 个根因的大致分类",
        "能画出请求链路：SSE → Harness → BaseAgent → Skill → Tool → Memory → Trace → Eval",
        "能讲出三个真实踩的坑：CORS / H5 SSE / 欠费报错裸奔",
        "能说清 SkillSelector 的匹配权重（正则 +3 / 开头 +1 / 子串 +2）",
        "能说清为什么不能按条数裁剪记忆（tool_call/tool_result 配对）",
        "能说清降级三件事：不重复校验 / 不重复扣分 / 不混入统计",
        "准备好 5 条不足，且能说清优先级",
        "简历上每个数字都能给复现命令",
    ]:
        bullet(doc, "☐ " + item)

    path = os.path.join(OUT_DIR, "面试拷打_知爱全域智能体.docx")
    doc.save(path)
    return path


if __name__ == "__main__":
    print(doc_ai_agent())
