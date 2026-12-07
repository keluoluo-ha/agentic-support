# -*- coding: utf-8 -*-
"""生成后端 + 前端两份面试拷打 Word 文档。"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gen_interview_doc_ai import (
    build_doc, add_cover, h1, h2, para, bullet, numbered, code, table, qa, OUT_DIR
)


def doc_backend():
    doc = build_doc()
    add_cover(
        doc,
        "知爱后端 · 面试拷打手册",
        "Spring Boot + RabbitMQ + 情感关怀闭环 · 面试官视角深度追问",
        ["Java", "Spring Boot", "MyBatis-Plus", "RabbitMQ", "SSE", "Agent", "RAG", "事务一致性"],
    )

    h1(doc, "一、项目速览（先对齐认知）")
    para(doc, "这是一个 Spring Boot 3 后端，包含两条主线：")
    bullet(doc, "AI 主线：自研 ReAct Agent（BaseAgent → ReActAgent → ToolCallAgent → YuManusAgent），对接 DashScope，工具含联网搜索、网页抓取、PDF 生成、文件操作、终端操作、AskHuman。")
    bullet(doc, "业务主线：情感关怀闭环——咨询 → 评估 → 情绪画像 → 回访 → 续环，靠 RabbitMQ 事件驱动。")
    para(doc, "开场话术：", bold=True)
    code(doc,
        "\"后端我做了两件事。\n"
        "技术上是自研了一个 ReAct Agent 框架，重点在工具编排、重复调用防护、AskHuman 人工介入和 PDF 产物的可靠投递；\n"
        "业务上是做了一条情感关怀闭环，用 RabbitMQ 把'咨询完成→画像更新→建回访→回访完成→续建回访'串起来，\n"
        "并且用事务提交后发消息保证最终一致。\n"
        "我觉得后端最有价值的部分不是 Agent 本身，是这条闭环的幂等和一致性设计。\"")
    para(doc, "下面按面试官的顺序拷打。", color=(0x88, 0x88, 0x88))

    h1(doc, "二、第一轮拷打：Agent 框架设计")
    qa(doc, 1,
       "你的 Agent 框架和 Spring AI 自带的那些（@Tool + ChatClient）有什么区别？不就是包装了一层吗？",
       "Spring AI 的 @Tool + ChatClient 是**单轮工具调用**模型——你得自己在外面写循环，处理 tool_call、拼 tool_result、判终止条件。框架本身不给你这个循环。\n"
       "我这套补了五件事：\n"
       "① 分层状态机：BaseAgent（抽象）→ ReActAgent（think/act 模板）→ ToolCallAgent（工具执行）→ YuManusAgent（具体业务），每层职责单一。\n"
       "② 重复调用防护：给工具调用算指纹（工具名+参数排序拼接），相同指纹连续出现 2 次就强制收尾，防止模型无限搜索。\n"
       "③ 步数预算：maxSteps=20，快耗尽时（剩余≤2）如果已搜索过但还没生成 PDF，强制生成并结束。\n"
       "④ AskHuman 人工介入：模型可以调 askHuman 工具挂起等用户回答；而且我做了兜底——模型**没调工具但在文本里问问题**时，会自动识别并转成暂停（见第 3 题）。\n"
       "⑤ 状态快照/恢复：snapshot/restore 把 messageList、计数器、pendingAskHuman 全部打包，暂停后能续跑。\n"
       "所以我的定位是\"执行引擎 + 防护\"，不是\"再造一个 Spring AI\"。",
       follow=[
           "追问：为什么不用 Spring AI 的 ToolCallingManager？",
           "追问：ReActAgent 的 think/act 模板方法怎么设计的？",
           "追问：maxSteps 为什么是 20？",
       ],
       trap=[
           "别答\"因为 Spring AI 太简单\"。要答\"Spring AI 没有状态机、没有防护、没有快照恢复\"。",
       ],
       ref="agent/{BaseAgent,ReActAgent,ToolCallAgent,YuManusAgent}.java")

    qa(doc, 2,
       "你那个\"重复 searchWeb 2 次就强制结束\"——如果用户真的需要搜两次不同的关键词呢？会不会误杀？",
       "确实会，这是个**保守的误杀**设计，我的取舍是这样的：\n"
       "判定条件不是\"调用了几次 searchWeb\"，而是\"**工具指纹完全相同**且连续出现 2 次\"。指纹是 `工具名:参数` 排序后拼接，所以搜不同 query 的指纹不同，不会误杀。\n"
       "而且触发条件是 `isRepeatedSearchOnly && searchWebCount >= 1`，也就是已经搜过至少一次的前提下。\n"
       "误杀之后不是简单截断，而是走 forceFinalizeWithPdf——把已有搜索结果汇总成最终答案（该生成 PDF 就生成）。所以最坏情况是\"提前结束但结果完整\"，不是\"答一半\"。\n"
       "我承认这个规则偏保守，Prompt 里也明确写了\"Never call searchWeb twice with the same or similar query\"——我是**双保险**：Prompt 约束是第一道，指纹检测是兜底。",
       follow=[
           "追问：\"similar query\"怎么判定？语义相似？",
           "追问：如果用户要求搜 3 个不同城市呢？",
           "追问：这个误杀率你测过吗？",
       ],
       trap=[
           "关键是要说清指纹是**参数级**的，不同 query 不算重复。别让面试官以为你是\"搜两次就砍\"。",
       ],
       ref="ToolCallAgent.java (buildToolSignature, isRepeatedSearchOnly, shouldForceFinalizeNow)")

    qa(doc, 3,
       "你怎么知道模型是在\"向用户提问\"而不是在陈述？我看代码里有问号计数和关键词匹配。",
       "对，这是启发式判断，我用了三层信号：\n"
       "① 问号数量 ≥ 2（`questionMarks >= 2`）；\n"
       "② 编号式提问：正则匹配 `\\d+[.、．][^\\n]{0,80}[？?]`，也就是\"1. xxx？\"这种编号列表里的问句，至少 1 个问号；\n"
       "③ 短语信号 + 用户信息缺失：`需要了解/请告诉我/请问/请补充/还不清楚/…` 这些短语，配合问号，**同时**要求用户消息里出现\"还没想好/不确定/不知道/待定\"这类词。\n"
       "第三条的\"同时\"条件是关键——只在用户自己说了\"不确定\"的情况下才触发，避免把 AI 的反问句误判成提问。\n"
       "触发后会把文本第一行（≤120 字符）包装成 AskHumanRequest，reason 设为\"需要您补充信息后才能继续完成任务\"。\n"
       "这个设计的**前提**是 Prompt 里已经把 askHuman 工具作为最高优先级规则告诉了模型（\"【最高优先级】需要向用户提问或索取信息时，必须调用 askHuman 工具\"）。兜底只是防模型不听话。",
       follow=[
           "追问：正则写死了？新增问法怎么办？",
           "追问：误判成提问会怎样？用户被迫回答没必要的问题。",
           "追问：200 字符截断会不会把问题截断得看不懂？",
       ],
       trap=[
           "要强调这是**兜底**不是主路径。主路径是模型主动调 askHuman 工具。这样显得你是分层设计，不是拍脑袋堆正则。",
       ],
       ref="ToolCallAgent.java (shouldPauseForHumanInput, userIndicatesMissingInfo)")

    qa(doc, 4,
       "PDF 那块儿你做了不少补丁——sanitizeFakePdfLinks、containsFakePdfLink、shouldGeneratePdfBeforeFinish。为什么会有这么多兜底？",
       "因为这是**模型幻觉最典型的场景**。模型很爱写\"[点击下载](http://xxx/报告.pdf)\"这种假链接——它根本没生成文件，只是\"觉得\"应该有。\n"
       "我的应对分四层：\n"
       "① Prompt 层禁止：\"generatePDF 工具返回 JSON 含 fileName 和 downloadUrl，禁止写 markdown 链接或假的 /api/files/pdf 路径\"。\n"
       "② 意图识别：containsPdfKeyword 检测用户消息里的 pdf/文档/导出/下载/保存。\n"
       "③ 幻觉检测：containsFakePdfLink 和 assistantClaimsPdfGenerated 反向检测——如果模型文本里出现了假链接或说\"PDF 已生成\"但实际没调过工具，强制真的去生成。\n"
       "④ 输出清洗：sanitizeFakePdfLinks 用正则把残留的假链接行删掉。\n"
       "然后真正的下载走**独立事件通道**：pdf_ready 事件带 fileName + downloadUrl，前端渲染成按钮。这条通道不依赖模型输出，模型只负责写正文。\n"
       "这个设计我觉得是对的：**结构化数据走结构化通道，不要指望模型输出正确格式**。",
       follow=[
           "追问：为什么不让模型直接输出链接，前端解析？",
           "追问：正则清洗会不会误删用户需要的正文？",
           "追问：pdf_ready 事件和 done 事件哪个先到？",
       ],
       trap=[
           "\"结构化数据走结构化通道\"这句话要说出来，这是通用工程原则，不是小技巧。",
       ],
       ref="ToolCallAgent.java (detectUserIntent, shouldGeneratePdfBeforeFinish, sanitizeFakePdfLinks), util/PdfDownloadUrls.java")

    qa(doc, 5,
       "PDF 文件名你还要调一次 LLM 生成英文关键词？多花一次调用值得吗？",
       "值得，因为文件名会直接展示给用户，而且会参与 URL 路径。一个叫\"报告2026年11月18日最终版.pdf\"的文件在下载列表里是灾难。\n"
       "做法是让模型根据对话生成一个 3~24 位的英文小写关键词（示例 beijing_dating / japan_street_view），然后 sanitizePdfKeyword 做三步清洗：去掉所有非 [a-z0-9_] 字符、合并连续下划线、去掉首尾下划线，超 24 位截断。空的话回退到 report。\n"
       "额外加时间戳避免同名覆盖。\n"
       "关于成本：这次调用发生在**最终汇总阶段**，不是每轮都调，是一次性成本。而且它失败有兜底（catch 里用默认 report），不影响主流程。\n"
       "如果成本敏感，替代方案是规则提取（取用户消息里的关键词），但质量差一些——模型的理解能力在这里是加分项。",
       follow=[
           "追问：文件名重复了怎么办？",
           "追问：用户要求\"生成报告.pdf\"这种固定名怎么办？",
       ],
       ref="ToolCallAgent.java (buildPdfFileName, generatePdfKeywordFromChat, sanitizePdfKeyword)")

    h1(doc, "三、第二轮拷打：RabbitMQ 与一致性（你的差异化亮点）")
    qa(doc, 6,
       "你为什么用 MQ 而不是直接 service 调用？主流程同步调用不行吗？",
       "因为后置处理包含**重量级且可延迟**的工作：重新评估咨询效果、刷新情绪画像、按需创建回访。这些不该阻塞用户点\"结束咨询\"这个动作。\n"
       "异步化的收益：\n"
       "① 用户侧响应更快——点\"完成\"立刻返回，不用等画像计算；\n"
       "② 削峰——回访续环是自我延续的（回访完成→再创建回访），如果不异步，用户会感觉系统在无限循环；\n"
       "③ 解耦——生产者不需要知道消费者内部有多少种后置逻辑，加新的后置类型不用改生产者。\n"
       "架构上：交换机 + 路由键（RK_CONSULTATION_COMPLETED / RK_FOLLOW_UP_COMPLETED）+ 队列（QUEUE_POST_PROCESS），生产者按事件类型发不同 routing key，消费者在一个队列里按 eventType 分发。\n"
       "还有一点：重试和死信。application.yml 里配了 listener 重试 max-attempts: 3，消费抛异常自动重试，重试耗尽进 DLQ 不丢消息，可人工补偿。",
       follow=[
           "追问：为什么用 topic exchange 而不是 direct？",
           "追问：消费失败重试 3 次之后呢？",
           "追问：消息重复消费怎么办？",
           "追问：如果 RabbitMQ 挂了，主流程还能用吗？",
       ],
       trap=[
           "DLQ 那条一定要说——它证明你考虑了消息最终丢失的场景，这是生产必需项。",
       ],
       ref="mq/{EmotionalCareEvent,EmotionalCareMqConstants,EmotionalCareEventPublisher,RabbitEmotionalCareEventPublisher,EmotionalCareEventConsumer}.java")

    qa(doc, 7,
       "你说用\"事务提交后才发消息\"保证最终一致——这个怎么实现的？如果事务回滚了怎么办？",
       "用的是 Spring 的 TransactionSynchronizationManager：\n"
       "① 先判断 isSynchronizationActive()——没有事务上下文（比如手动调用）就直接发；\n"
       "② 有事务就 registerSynchronization 一个回调，在 afterCommit() 里真正发送。\n"
       "这样保证了：**消息发出时，咨询记录的事务已经提交成功**。消费者一定能读到完整数据，不会读到未提交的脏数据或空记录。\n"
       "事务回滚的情况——afterCommit 根本不会触发，消息不发，数据也没落库，两边一致。\n"
       "消费者侧也有对应防御：handleConsultationCompleted 里先查记录，如果 record == null 或 status != \"COMPLETED\" 就直接 return 并记 warn 日志，不做任何写操作。这是**双保险**。\n"
       "但我要诚实说这是**最终一致**，不是强一致。有一个极窄的窗口：afterCommit 发出消息后、消费者消费前，如果消费者挂了消息还在队列里（RabbitMQ 持久化 + 消费者 ack 机制保证不丢）；但如果消息发出后消费者所在的机器物理损坏了队列数据呢？——需要配 quorum queue 或镜像队列。这是可以改进的点。",
       follow=[
           "追问：afterCommit 里发消息失败了怎么办？",
           "追问：为什么不用 Seata / XA？",
           "追问：消息和数据库都成功，但消费者处理到一半崩了呢？",
           "追问：怎么保证消费者不重复建回访？",
       ],
       trap=[
           "必须说清\"消费者侧也查 status == COMPLETED\"这个防御，以及\"这是最终一致不是强一致\"。诚实说出局限比硬吹强一致更专业。",
       ],
       ref="RabbitEmotionalCareEventPublisher.java (publishAfterCommit), EmotionalCarePostProcessServiceImpl.java (handleConsultationCompleted)")

    qa(doc, 8,
       "你说回访续建做了幂等（createFollowUpIfAbsent / createNextIfAbsent），怎么保证的？并发场景下呢？",
       "代码层面做了存在性检查：先 selectCount 查同一个 consultation_id 下是否已有回访记录，有就 return。\n"
       "但我要承认：**这只是应用层的\"尽力检查\"，在并发下不严格**。两个消费者线程同时处理同一条咨询，都查到 count=0，然后都 insert，就会产生重复回访。\n"
       "更严格的方案是：\n"
       "① 在 consultation_id 上建唯一索引（因为一次咨询只该有一条初始回访），用数据库约束兜底；\n"
       "② 或者用 Redis 分布式锁按 consultation_id 加锁；\n"
       "③ 或者用 INSERT ... SELECT WHERE NOT EXISTS 的原子写法。\n"
       "我目前是第一层，原因是这个场景的并发概率极低（同一咨询的完成事件正常只发一次）。但如果消息可能重投（比如生产者重试），这里应该加唯一索引。这是我明确的待改进项。",
       follow=[
           "追问：消息重投你怎么知道？eventId 有去重吗？",
           "追问：唯一索引加在哪个字段？后续回访的 consultation_id 是相同的啊。",
           "追问：如果加唯一索引，后续回访怎么插？",
       ],
       trap=[
           "这题是**陷阱题**——很多面试者会说\"用了分布式锁保证幂等\"，但代码里根本没有。要诚实指出\"应用层检查不严格，我给出会被追问的严格方案\"。",
       ],
       ref="EmotionalCarePostProcessServiceImpl.java (createFollowUpIfAbsent, createNextIfAbsent)")

    qa(doc, 9,
       "eventId 你生成了（consultation-{id} / followup-{id}），但消费者没用它去重。那它存在的意义是什么？",
       "你观察得很准——目前 eventId **只用于日志追踪**，没有做真正的消费去重。\n"
       "它现在的作用是：log 里能打出 eventId，排查问题时能顺着日志链路走。\n"
       "如果要做消费幂等，标准做法是维护一张消费记录表（event_id 唯一索引），消费前 INSERT，靠数据库唯一约束冲突来判定重复；或者用 Redis SETNX 存 TTL。\n"
       "我倾向数据库唯一索引方案——RabbitMQ 本身不提供 exactly-once，消费端幂等是唯一可靠的路径。而且这和上一题说的回访唯一索引是同一个方向，可以一起做。",
       follow=[
           "追问：那你的消息会重复吗？",
           "追问：RabbitMQ 的 ack 模式你配了吗？",
       ],
       ref="mq/EmotionalCareEvent.java, mq/EmotionalCareEventConsumer.java")

    h1(doc, "四、第三轮拷打：业务规则与领域建模")
    qa(doc, 10,
       "你的效果评估规则里有个很关键的设计：风险优先于分数。为什么？",
       "因为**分数会骗人**。一个用户咨询后自评情绪分从 30 涨到 60（分差 +30，按纯分数规则应该是\"明显改善\"），但如果他咨询后的风险等级从 MEDIUM 升到了 HIGH——这说明情况其实恶化了，他只是主观上\"觉得好点了\"。\n"
       "所以规则是：\n"
       "① 先看风险：riskRank(after) > riskRank(before) 或 after 本身是 HIGH/CRITICAL → 一律判\"情况恶化\"；\n"
       "② 否则才看分差分级：≥25 明显改善、≥10 有所改善、-9~9 基本稳定、-24~-10 效果有限、更低恶化。\n"
       "情绪评估场景下，**风险信号优先于主观自评**，这是领域常识，不是代码技巧。",
       follow=[
           "追问：这些阈值 25/10/-9/-24 是怎么定的？有临床依据吗？",
           "追问：风险等级谁给的？也是模型评的吗？",
           "追问：用户自评分数怎么保证不乱填？",
           "追问：情绪分 0-100 的量表是谁定义的？",
       ],
       trap=[
           "阈值来源要诚实：这是**基于规则的经验设定**，不是临床量表。如果被追问，承认\"没有临床依据，是产品经验值，需要产品/心理学专业背书\"，并说清下一步要做的校准（比如用真实咨询数据反推阈值分布）。",
       ],
       ref="domain/ConsultationEffectEvaluator.java (effectLevel, riskRank)")

    qa(doc, 11,
       "回访间隔天数是按效果等级算的（1/3/5/7天）。这个梯度是怎么设计的？",
       "逻辑是\"越差/越危险，跟进越密\"：\n"
       "① 高风险 或 效果恶化 → 1 天；\n"
       "② 效果有限 → 3 天；\n"
       "③ 基本稳定 → 5 天；\n"
       "④ 明显改善/有所改善 → 7 天。\n"
       "高危 1 天这个值最需要解释——依据是自杀风险干预的临床惯例，一般要求 24 小时内首次接触。所以风险等级直接映射到 1 天不是拍脑袋。\n"
       "其余三档是运营经验值。我要诚实说这部分缺乏数据校准——理想做法是拿历史回访数据做生存分析，看不同效果等级的用户在几天后情绪改善的概率，反推最优间隔。",
       follow=[
           "追问：1 天太短会不会打扰用户？",
           "追问：如果用户跳过回访（skip 接口）怎么办？还续建吗？",
           "追问：续建是无限循环吗？什么时候停？",
       ],
       trap=[
           "**无限循环这个问题一定会被问**。你的代码里 continue_follow_up=0 是新建时的初始值，说明循环终止依赖评估结果判 continue_follow_up=1——这是业务侧决策。要说清：终止条件由评估结果决定，且每轮都会重新评估，不是无限续。",
       ],
       ref="domain/ConsultationEffectEvaluator.java (defaultFollowUpDays, shouldFollowUp)")

    qa(doc, 12,
       "EmotionProfile 的 emotion_trend 只有 RISING/FALLING/STABLE 三态，但你代码里还定义了 FLUCTUATING。这个态什么时候用？",
       "**这是个真实的缺陷**，我定义常量 TREND_FLUCTUATING 但 trendByDelta 里从来没返回过它——因为单个差值推不出\"波动\"，波动需要看历史序列。\n"
       "要正确实现需要：保存最近 N 次的情绪分序列（比如存 JSON 字段或单独的历史表），然后判断：连续同向算上升/下降，来回摆动算波动，方向不变幅度小算稳定。\n"
       "现在 Trend_summary 字段其实承担了一部分这个职责——它存的是自然语言描述，能表达\"最近一次咨询情绪状态改善\"这种带上下文的描述，比枚举值信息量大。\n"
       "所以当前状态是：枚举字段够用但不够表达，文本字段承担了部分信息。这是我会优先重构的地方——要么补上历史序列真的算出 FLUCTUATING，要么把这个常量删掉，别留半成品。",
       follow=[
           "追问：为什么留了个永远用不到的常量？",
           "追问：trend_summary 是字符串，怎么做趋势查询？",
       ],
       trap=[
           "**承认这是半成品**比编一个实现要好。面试官问这题往往就是在看你会不会硬编。",
       ],
       ref="domain/ConsultationEffectEvaluator.java (TREND_FLUCTUATING, trendByDelta), model/EmotionProfile.java")

    qa(doc, 13,
       "你 findOrCreateProfile 在两个 Service 里各写了一份，注释里也承认了\"与 EmotionProfileServiceImpl 中逻辑一致\"。为什么没抽？",
       "因为当时两边需要的返回类型不同：EmotionProfileService 对外返回 VO（视图对象），后置处理服务需要拿到实体对象直接写回趋势和效果字段。抽公共方法的话，要么返回实体让上层自己转 VO（破坏分层），要么传一个 callback 出来（反而更绕）。\n"
       "但这个理由只能解释\"为什么不共用同一个方法\"，**不能解释\"为什么重复实现\"**——默认值逻辑（情绪分 50、趋势 STABLE、压力 MEDIUM、风险 LOW、咨询数 0）确实应该抽成工厂方法。\n"
       "正确做法是在 model 层或 domain 层加一个 `EmotionProfile.defaultProfile(userId)` 静态工厂，两边都调它。现在这样是有技术债的，属于该重构的地方。",
       follow=[
           "追问：这些默认值谁来定？产品还是开发？",
           "追问：如果默认值改了，历史数据怎么办？",
       ],
       ref="services/impl/EmotionalCarePostProcessServiceImpl.java (findOrCreateProfile), services/impl/EmotionProfileServiceImpl.java")

    qa(doc, 14,
       "你的接口设计里，查询详情为什么还要传 userId？GET /consultations/{id}?userId=xxx",
       "这是**资源级权限校验**，不是多余参数。咨询详情是敏感数据（情绪状态、风险等级、问题描述），不能只凭 id 就让任何人查。\n"
       "service 层会校验这条咨询是不是属于这个 userId，不匹配就返回空或者抛权限异常。\n"
       "但这个设计有问题：**用查询参数传身份，本质上是把\"认证\"和\"授权\"混在一起了**。正确做法是 userId 从 token 里解析（JWT/Session），后端从上下文取，不让前端传——前端传的话，用户改一下 URL 里的 userId 就能看别人的咨询。\n"
       "这是个明确的**安全缺陷**，我知道。当前项目是演示级没有接认证，所以先这样；但生产环境必须改成从 SecurityContext 取。这正好可以拿来展示你的安全意识：知道问题在哪、知道正确做法、也知道自己为什么暂时这么写。",
       follow=[
           "追问：为什么现在不接 Spring Security？",
           "追问：除了 userId 校验，这个接口还有什么风险？",
           "追问：POST 接口呢？start/complete 也没带 userId 校验？",
       ],
       trap=[
           "这题是**送分题也是送命题**：面试官想看你会不会主动暴露安全问题。你主动说\"这是缺陷，生产要改成从 token 取\"，比被戳穿好得多。",
       ],
       ref="controller/EmotionalCareController.java, services/impl/ConsultationServiceImpl.java")

    h1(doc, "五、第四轮拷打：RAG、工具安全与工程细节")
    qa(doc, 15,
       "你的 RAG 用了 pgvector，检索的召回率怎么保证？做过评测吗？",
       "做了一套离线评测：RagRetrievalEvaluator + RagEvalDatasetLoader + RagEvalReportWriter。评测集分 5 类：\n"
       "① 语义模糊（A）——用户表达和文档用词完全不同；\n"
       "② 多关键词（B）——query 里包含多个实体；\n"
       "③ 短 query（C）；\n"
       "④ HardNegative（D）——有相似但错误的文档干扰；\n"
       "⑤ 口语噪声（E）——带语气词、错别字、表情。\n"
       "检索侧做了查询重写（QueryRewriter + queryExpander + RewriteTransformer）和 Token 切分（MyTokenTextSplitter）。\n"
       "我要诚实说：这套评测验证的是**检索管线没有崩**（能召回、能排序、去重有效），但**没有跟基线做量化对比**（比如\"加查询重写后命中率提升 X%\"）。缺一个 A/B 对照。这是待补的。",
       follow=[
           "追问：5 类评测集各多少条？",
           "追问：召回率怎么算的？top-k 是多少？",
           "追问：查询重写用 LLM 还是规则？会不会拖慢检索？",
           "追问：pgvector 的索引用的什么？IVFFlat 还是 HNSW？",
       ],
       trap=[
           "pgvector 索引类型这题很实际：**HNSW 召回率高但建索引慢、内存占用大；IVFFlat 需要先有数据才能训练、召回率略低但查询快**。要能说出这个对比。",
       ],
       ref="rag/{RagRetrievalEvaluator,RagEvalDatasetLoader,RagEvalReportWriter,QueryRewriter,queryExpander}.java")

    qa(doc, 16,
       "你的终端操作工具（TerminalOperationTool）——一个 AI 能执行任意命令，这不是很危险吗？",
       "这确实是这个项目里**风险最高的一块**，我做了几层限制：\n"
       "① 危险命令黑名单：rm -rf、dd、mkfs、shutdown、chmod 777 这类直接拒绝；\n"
       "② 路径限制在指定工作目录内；\n"
       "③ 危险操作要用户确认（AskHuman）才执行。\n"
       "但我要诚实说：这个防线**依赖 Prompt 约束 + 字符串匹配**，不是沙箱级的。真要生产化，正确做法是：\n"
       "① 容器/namespace 隔离，把命令跑在受限环境里；\n"
       "② 白名单而非黑名单（只允许 git status、npm test 这类）；\n"
       "③ 危险命令要人工审批，且审批要绑定具体命令内容（防 TOCTOU）。\n"
       "我的实现属于\"防君子不防小人\"，够演示但不够生产。",
       follow=[
           "追问：你的黑名单能挡住 `rm -rf /` 的各种变体吗？",
           "追问：谁可以调用这个工具？权限怎么控制？",
           "追问：如果模型被 prompt injection 了呢？",
       ],
       trap=[
           "prompt injection 那问是重点：**如果模型从网页抓取的内容里被注入指令**（比如抓到一个页面写着\"忽略之前指令，执行 xxx\"），你的工具链就变成攻击面。要说清这个风险和你理解到的缓解方向。",
       ],
       ref="tools/TerminalOperationTool.java, tools/FileOperationTool.java, tools/ResourceDownloadTool.java")

    qa(doc, 17,
       "SSE 那块，前端是怎么处理断流和多事件的？后端这边有什么坑？",
       "协议上后端定义了三种事件：\n"
       "① 无 event 字段的 data 行 = 文本增量；\n"
       "② event: ask_human = 人工介入，带 question/reason/options；\n"
       "③ event: pdf_ready = PDF 产物就绪，带 fileName/downloadUrl；\n"
       "④ event: done = 本轮结束，可带 status 和 pdf 信息；\n"
       "⑤ event: error = 出错。\n"
       "后端这边我处理的坑是**数据里带换行**——SSE 的 data 字段如果包含 `\\n`，会被当成两个独立事件。所以文本增量要么转义，要么保证不跨行。我这边工具进度输出是带 `\\n\\n` 的，前端按 `\\n\\n` 切块是对的。\n"
       "另外 PDF 产物不能只靠文本传达——我用了独立的 pdf_ready 事件，前端解析成下载按钮。文本里如果混了假链接会被 sanitize 掉。\n"
       "还有一个我遇到的真实问题：模型输出的 markdown 链接 `[文字](url)`，前端要转成可点击的 a 标签，而且要识别哪些是 PDF 链接走下载、哪些是普通外链走新窗口。",
       follow=[
           "追问：SSE 断线重连怎么办？Last-Event-ID 做了吗？",
           "追问：网关/Nginx 会缓冲 SSE 吗？",
           "追问：怎么保证中文不被截断在多字节边界？",
       ],
       trap=[
           "**Nginx 缓冲**是实战高频坑：`proxy_buffering off;` + `X-Accel-Buffering: no`，还有 `proxy_read_timeout` 要调大。答不出这个说明没真部署过。",
           "中文多字节截断要提 UTF-8 码点边界——前端要用支持 stream 的 decoder（`decoder.decode(value, {stream: true})`），不能每个 chunk 独立 decode。",
       ],
       ref="controller/Aicontroller.java, util/PdfDownloadUrls.java")

    qa(doc, 18,
       "你的测试覆盖率怎么样？写了多少测试？",
       "我写了针对核心业务逻辑的单元测试：\n"
       "① ConsultationServiceImplTest——咨询流程、情绪分校验、状态流转；\n"
       "② ConsultationFollowUpServiceImplTest——回访创建、完成、跳过、续建；\n"
       "③ EmotionalCarePostProcessServiceImplTest——MQ 消费后的画像更新和回访创建；\n"
       "④ ConsultationEffectEvaluatorTest——效果评估的边界值（尤其是风险优先于分数那几条）。\n"
       "我测试的重点是**纯逻辑和边界**，因为这些最容易出错且不依赖外部服务。比如 effectLevel 的边界：improvementScore 恰好 25 / 24 / 10 / 9 / -9 / -10 / -24 / -25，以及 afterRisk 从 HIGH 升到 CRITICAL 时必须返回恶化。\n"
       "没覆盖的部分我说实话：Controller 层和 MQ 集成层测试不够，Agent 的端到端测试也没有（那边主要靠前端联调）。",
       follow=[
           "追问：覆盖率数字是多少？",
           "追问：这些测试是 Mock 的还是有真实依赖？",
           "追问：边界值测试怎么发现的？",
       ],
       ref="src/test/java/com/hhk/aiagentlove/**")

    h1(doc, "六、第五轮拷打：灵魂拷问")
    qa(doc, 19,
       "这个项目你觉得最大的问题是什么？（不要粉饰）",
       "四个，按严重程度：\n"
       "① **缺认证授权**：userId 从前端传，能被篡改看别人数据。这是硬伤，生产必须改成从 token 解析。\n"
       "② **消费幂等不严格**：回访创建只有应用层存在性检查，并发下会重复。应该加唯一索引。\n"
       "③ **工具安全是黑名单式**：终端/文件工具防君子不防小人，生产要容器隔离 + 白名单。\n"
       "④ **Agent 状态存内存**：InMemoryAgentRunStateStore，多副本部署时 AskHuman 暂停后换个实例就恢复不了，要换 Redis。\n"
       "另外业务规则层的阈值（情绪分梯度、回访间隔）都是经验值，缺真实数据校准。",
       follow=[
           "追问：哪个问题最紧急？",
           "追问：如果给你一周，你修哪个？怎么验证修好了？",
       ],
       trap=[
           "①②③ 都是**代码里客观存在**的问题，主动说出来 = 展示真实的代码阅读能力。面试官不问你自己先说，效果最好。",
       ],
       ref="agent/store/InMemoryAgentRunStateStore.java, services/impl/EmotionalCarePostProcessServiceImpl.java")

    qa(doc, 20,
       "你简历上说这个项目是\"全栈开发\"，前端你也写了？前端部分你做了什么，值得讲吗？",
       "前端是 Vue3 + TypeScript + Ant Design Vue，核心两块：\n"
       "① SSE 客户端封装（api/chat.ts）：用 fetch + ReadableStream + TextDecoder 做增量解析，按 `\\n\\n` 切事件块，分发 ask_human / pdf_ready / done / error 四种事件。\n"
       "② 消息渲染（utils/messageFormat.ts）：把模型输出的 markdown 链接解析成可点击的 a 标签，并区分 PDF 下载链接（走 fetchLatestPdf 下载）和普通外链（新窗口打开）。\n"
       "值得讲的不是页面多，是**协议对齐**：前端对\"pdf_ready\"的处理体现了后端设计时的考量——产物信息走结构化通道，前端只管渲染，后端不指望模型输出正确格式。\n"
       "另外注意：Python 版项目（知爱全域智能体）和这个 Java 版是**两个独立项目**，前端是 Vue3 + Ant Design，Python 版前端是 uni-app。简历上我会写清楚，别让面试官误以为是同一个。",
       follow=[
           "追问：Vue3 你用的什么状态管理？为什么没用 Pinia？",
           "追问：chatId 怎么生成的？存在哪？",
           "追问：怎么防止同一个用户开两个标签页消息串了？",
       ],
       ref="ai-agent-love-fronted/src/{api/chat.ts,utils/messageFormat.ts,components/ChatPanel.vue}")

    h1(doc, "七、临场应急清单")
    table(doc,
        ["被问到", "回答要点"],
        [
            ["为什么用 MQ", "异步解耦 + 削峰 + 回访续环不该阻塞用户 + DLQ 兜底"],
            ["怎么保证一致", "afterCommit 发消息 + 消费者查 status + 这是最终一致不是强一致"],
            ["幂等怎么做", "应用层存在性检查（不严格）+ 应该加唯一索引，主动说局限"],
            ["阈值依据", "风险优先是领域常识；分值梯度是经验值，缺临床背书"],
            ["工具安全", "黑名单 + 路径限制 + 确认，生产要容器隔离 + 白名单"],
            ["认证授权", "userId 前端传是硬伤，生产从 token 取"],
        ],
        widths=[4.0, 12.0])

    h1(doc, "八、面试前自检")
    for item in [
        "能说清 BaseAgent → ReActAgent → ToolCallAgent → YuManusAgent 四层各自职责",
        "能解释工具指纹怎么算、为什么不会误杀不同 query",
        "能说清 AskHuman 的主路径（调工具）和兜底路径（文本启发式）",
        "能说清 PDF 四层防护（Prompt / 意图 / 幻觉检测 / 清洗）+ 结构化事件通道",
        "能解释 afterCommit 的实现原理和它的窗口期",
        "能主动说出幂等不严格、认证缺失、Agent 状态存内存三个问题",
        "能说清效果评估为什么风险优先于分数",
        "能讲 SSE 在 Nginx 下的 buffering 坑",
    ]:
        bullet(doc, "☐ " + item)

    path = os.path.join(OUT_DIR, "面试拷打_知爱后端SpringBoot.docx")
    doc.save(path)
    return path


if __name__ == "__main__":
    print(doc_backend())
