# 履约平台开发约定

- 智能中枢是日常开发目标。先从 `ops/logistics-dashboard-hub` 创建功能分支，向 `ops/logistics-dashboard-hub` 提交 PR。共享逻辑与部署适配分开提交，便于两个站点各自验收。
- 只涉及 Cloudflare 的维护从 `main` 开分支。两站都需要的功能按需另开 PR 到 `main`，挑选相关提交并在 Cloudflare 环境验证。`main` 的发布工作流会响应指定路径的更新。
- 中枢的代码合并与站点发布分开进行。先合并 PR，核实合并提交的测试和代码树，再用 python deploy/hub_release_preflight.py --live-sha <运行提交> --approved-sha <合并提交> --out <新目录> 打包。仅发布该版本包，上线后比对网页、调度器和清单中的文件哈希。站点项目任务先用 `list_sites` 核对 `logistics-dashboard`（站点 11）及 `canManage: true`。修改已有项目文件前先读取，用返回的 `revision` 写入。仅在用户明确要求上线时调用 `publish_site_release`，列出本次发布文件，启动入口为 `deploy/run_site.py`。
- Windows 源站负责 Cloudflare 数据采集。中枢后台独立采集 WMS、17TRACK、万邑通和云途。中枢使用本站数据库、角色及同步流程。代码提交和站点发布包仅含所需代码与参考资源，业务数据走独立的数据同步流程。
