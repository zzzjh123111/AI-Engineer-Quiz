# 素材检索与 CSV 导出

## 本地运行

在仓库根目录使用 Python 3.10+。以下命令适用于 Windows PowerShell。

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -e '.[dev]'
$env:KEEPSTACK_AI_ENABLED = 'false'
$env:KEEPSTACK_OCR_ENABLED = 'false'
.\.venv\Scripts\python -m keepstack seed
.\.venv\Scripts\python -m keepstack
```

在新的数据目录执行一次 seed，会生成 24 个素材和 3 个集合。默认目录为 `data/`，也可以在运行 seed 和服务前设置 `KEEPSTACK_DATA_DIR`。Linux 和 macOS 可将命令中的解释器换为 `.venv/bin/python`，并用 `export` 设置环境变量。

## 复现业务场景

1. 在 <http://localhost:8000> 用演示账号 `admin` / `admin` 登录。在 Library 点击 Next 到第二页，点击 **Export all matches (CSV)**。页面每页显示 12 条，下载文件应包含 24 条素材。
2. 搜索 `harbor`，选择集合 **Environment & Survey**、类型 **Image**。在 **Include all tags** 中分别输入 `approved` 和 `campaign`，每次按 Enter，再在 **Exclude any tags** 中添加 `internal`。选择 **Created · oldest first**。匹配总数应为 1，标题为 **Coastal survey photo**。移除排除标签后，另一条内部素材也应出现。
3. 保留排除条件并导出。CSV 应有表头和 1 条记录，描述包含“港口现场记录”。打开该素材，将描述改为 `Freshly edited jetty` 并保存，当前结果变为 0。此时导出仅有表头。将关键词换为 `jetty` 即可找到修改后的记录。

## 自动化验证

```powershell
.\.venv\Scripts\python -m pytest -q
```

`tests/test_search_export.py` 逐例在临时 SQLite 库生成数据，包含日期并列的匹配素材及只差一个条件的反例。测试通过登录后的 HTTP 接口比对两种排序下每一页的 UUID 与 CSV 顺序，并验证标签冲突、特殊字符、非法分页、未登录下载、标题描述和标签编辑，以及 205 条匹配记录的全量导出。

本地 Python 3.10.11 基础环境实测 38 项通过，2 项可选测试跳过。补齐 CLIP 和英文 OCR 环境后，用同一条 pytest 命令复跑，全套 **40 项通过、0 项跳过**，耗时 7.37 秒，另有 4 条弃用提示。

复现可选测试时，安装 `.[ai-local]`（本次 ONNX Runtime 为 1.23.2），将 `KEEPSTACK_MODEL_DIR` 指向可持久使用的模型目录，再运行 `python -m keepstack reindex` 下载项目指定的 CLIP 模型。该变量可让测试在创建临时数据库后仍找到模型。本次使用 Xenova/clip-vit-base-patch32 的版本 `6b7c523703ae26e39be4b03774966f8571c7f523`。将带有英文语言包的 Tesseract 加入 PATH（本次为 5.5.3），并设置 `KEEPSTACK_OCR_ENABLED=true`。两项原测试分别验证印刷文字图的跨模态相似度高于纯色图，以及导入图片后搜索 `quillfeather` 能命中对应素材。

Edge 实测从第 2 页导出 24 条、组合筛选导出 1 条、编辑后旧词导出仅表头，新词可查到修改后的记录。还验证了快速切换关键词、请求失败后重试、修改标题时保留描述原有换行，以及删除含点或斜杠的标签后素材仍可访问。

## 实现取舍与限制

- 列表、总数和 CSV 共用参数解析和参数化的 SQLite 匹配条件。关键词继续使用原 FTS5 索引及前缀分词逻辑，全空白不限制关键词，只有标点时返回空结果。时间相同时以素材主键按相同方向排序。分页用 limit/offset，跨请求的数据变更可能改变页边界。
- 标题、描述和标签的写入与 FTS 更新在同一事务中完成。页面条件改变时回到第一页，并取消旧请求。页面保留原生 JavaScript 和已有登录机制。
- CSV 使用 UTF-8 BOM，使用标准库处理逗号、引号和换行。`tags` 单元格是按名称排序的 JSON 字符串数组，无标签为 `[]`。读取时先解析 CSV，再解析该列的 JSON。
- 导出同步生成到内存。导出大小随匹配记录数增长。实现复用现有依赖，当前验证范围是关键词搜索及其导出。
- 原有详情抽屉在慢网络下快速切换两件素材时，较早的详情请求可能最后返回并显示旧素材。该限制涉及详情切换；搜索列表已验证会显示最新条件的结果。
- 开始开发时使用的是题目 ZIP。提交前已从 fork 恢复与 ZIP 完全一致的原始提交（`3aa137c`）及其历史，首轮作业按后端、前端、测试和说明补录为四个提交。本轮复核修正另作新提交。
