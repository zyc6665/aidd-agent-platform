# apps/api/app/api/v1/__init__.py
"""API v1模块"""

from fastapi import APIRouter, Depends
from app.api.v1 import (
    activities,
    admin_audit,
    agent,
    artifacts,
    auth,
    compounds,
    compound_versions,
    decisions,
    files,
    gpu,
    projects,
    results,
    system,
    targets,
    tasks,
    tool_packages,
    tool_templates,
    workspace,
    tool_categories,
    tool_workbench_admin,
    tools,
    users,
    verification,
    workflows,
    image_assets,
    datasets,
    data_versions,
    data_resources,
    exclusions,
    prediction_results,
    project_data_grants,
    project_quotas,
    uploads,
    campaigns,
    research_inference,
)

from app.feature_flags import require_feature_flag

api_router = APIRouter()

api_router.include_router(auth.router, prefix="/auth", tags=["认证"])
api_router.include_router(verification.router, prefix="/verification", tags=["验证码"])
api_router.include_router(users.router, prefix="/users", tags=["用户"])
api_router.include_router(tools.router, prefix="/tools", tags=["工具"])
api_router.include_router(tool_packages.router, prefix="/tool-packages", tags=["工具包"])
api_router.include_router(tool_templates.router, prefix="/tool-templates", tags=["工具模板"])
api_router.include_router(artifacts.router, tags=["科研产物"])
api_router.include_router(tool_categories.router)
api_router.include_router(tool_workbench_admin.group_router)
api_router.include_router(tool_workbench_admin.mapping_router)
api_router.include_router(tasks.router, prefix="/tasks", tags=["任务"])
api_router.include_router(files.router, prefix="/files", tags=["文件"])
api_router.include_router(gpu.router)
api_router.include_router(projects.router, prefix="/projects", tags=["研究项目"])
api_router.include_router(targets.project_router, prefix="/projects", tags=["靶点与结构"])
api_router.include_router(targets.router, tags=["靶点与结构"])
api_router.include_router(compounds.project_router, prefix="/projects", tags=["化合物与候选物"])
api_router.include_router(compounds.router, tags=["化合物与候选物"])
# 化合物版本历史 / 版本差异（docs/05 §4）：独立模块，无 prefix，路径里写全
# `/compounds/...`。feature flag 与 compounds 相同，开关关闭时两处一起消失。
api_router.include_router(compound_versions.router, tags=["数据版本"])
api_router.include_router(decisions.project_router, prefix="/projects", tags=["研发决策与阶段"])
api_router.include_router(results.project_router, prefix="/projects", tags=["结果与追溯"])
api_router.include_router(results.router, tags=["结果与追溯"])
api_router.include_router(system.router, prefix="/system", tags=["系统"])
api_router.include_router(workflows.router, prefix="/workflows", tags=["工作流"])
api_router.include_router(workspace.router, prefix="/workspace", tags=["工作台"])
api_router.include_router(datasets.project_router, prefix="/projects", tags=["数据集"])
api_router.include_router(datasets.router, tags=["数据集"])
api_router.include_router(data_versions.project_router, prefix="/projects", tags=["数据版本"])
api_router.include_router(data_versions.router, tags=["数据版本"])
# 项目配额（docs/05 §3、§9）：`/projects/{id}/quota` 读写 + `/compute/quota` 汇总。
# 两个 router 内部自带 feature flag 依赖，与 targets/compounds 的注册方式一致。
api_router.include_router(
    project_quotas.project_router, prefix="/projects", tags=["项目配额"]
)
api_router.include_router(project_quotas.router, prefix="/compute", tags=["项目配额"])
api_router.include_router(uploads.router, tags=["分片上传"])
api_router.include_router(image_assets.router, prefix="/admin/image-assets", tags=["管理员镜像资产"])
api_router.include_router(admin_audit.router, prefix="/admin/audit-logs", tags=["管理员审计日志"])
# 专业数据资源目录（DATA-04）：平台级 `/resources` + 项目级 `/projects/{id}/resources`。
api_router.include_router(
    data_resources.project_router, prefix="/projects", tags=["数据资源目录"]
)
api_router.include_router(
    data_resources.router, prefix="/resources", tags=["数据资源目录"]
)
# 专利 / 既有分子排除清单（MOL-02-7 / G2）：项目级 `/projects/{id}/exclusion-lists`
# + `/exclusion-lists/...` 清单、条目与相似性过滤。
api_router.include_router(
    exclusions.project_router, prefix="/projects", tags=["排除清单"]
)
api_router.include_router(exclusions.router, tags=["排除清单"])
# 项目间数据授权与化合物项目引用（DATA-01-5 / G7）：项目级
# `/projects/{id}/data-grants` 与 `/projects/{id}/compound-refs`。
api_router.include_router(
    project_data_grants.project_router, prefix="/projects", tags=["数据授权"]
)
# 预测结果（ADMET-05 / G3 / D-05 / D-08）：项目级
# `/projects/{id}/prediction-results` 写入、查询与多指标筛查。
api_router.include_router(
    prediction_results.project_router, prefix="/projects", tags=["预测结果"]
)
# 活性数据与导入批次（DATA-02-3 / DATA-03-4）：项目级
# `/projects/{id}/activities` 与 `/projects/{id}/import-batches`。
api_router.include_router(
    activities.project_router, prefix="/projects", tags=["活性数据"]
)
# 智能体工作台：编排层，仅复用既有工具任务，不新增执行器。
api_router.include_router(agent.router, prefix="/agent", tags=["智能体"])
# 研究任务模式（Campaign，DEV01）：独立开关控制整组路由，关闭时 404；
# 路由自身已写全路径（无额外 prefix），不影响既有快捷会话接口。
api_router.include_router(
    campaigns.router,
    tags=["研究任务"],
    dependencies=[Depends(require_feature_flag("AIDD_RESEARCH_MODE_ENABLED"))],
)
# 项目推理策略与路由预览（DEV12）：与研究任务共用研究模式开关，关闭时 404；
# 路由自身已写全路径（无额外 prefix）。
api_router.include_router(
    research_inference.router,
    tags=["推理策略"],
    dependencies=[Depends(require_feature_flag("AIDD_RESEARCH_MODE_ENABLED"))],
)
