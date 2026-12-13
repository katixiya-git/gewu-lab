"""AI 对话模块的内部实现。

这个包里放的全是「跟模型打交道」的零件，按一次对话的执行顺序读最顺：

1. ``llm.py`` / ``client.py``：拿到模型客户端（一个是 LangChain 封装，
   一个是裸 OpenAI SDK，前者给对话图用，后者给 embedding 用）；
2. ``state.py``：图的状态定义（消息列表 + 本轮路由结论）与四个意图常量；
3. ``context.py``：拼「当前时间 / 当前用户」，路由与分支都要用；
4. ``prompts.py``：路由提示词 + 四条分支各一份提示词；
5. ``router.py``：意图判定——让模型输出 ``RouteDecision``，判不出来就退通用；
6. ``tools.py``：8 个工具背后的业务查询（查实验室、查空档、校验预约……）；
7. ``agent_tools.py``：把上面的函数包装成 LangGraph 能识别的「工具」；
8. ``branches.py``：四条分支子图（各自绑白名单里的工具），工具清单是硬约束；
9. ``graph.py``：把路由、四条分支连成一张图（router 决定走哪条）；
10. ``runtime.py``：图的进程级单例，负责连 Redis 存对话上下文。

对外入口在 ``app.services.ai_service``（负责跑图、拼事件），
HTTP 路由在 ``app.api.routes.ai``。
"""
