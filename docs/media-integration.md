# 素材与交付接入

## 上传私有对象

Worker 为当前执行的授权槽位调用 `media.uploads.authorize_upload` 或 `execution_upload_grant`。签名绑定内容类型、大小和条件写入头 `If-None-Match: *`。同执行相同槽位重放返回原上传 ID 与对象键。同一槽位的授权条件不可改变。对象写入后由平台在事务外校验上传归属、槽位和元数据。对象键、凭据和媒体内容不进入浏览器公开契约。浏览器通过[预览接口](workbench-api.md)获得短期签名读地址。

## 登记与查询

平台在完成事务内登记该次执行的所有素材版本，并由生产后端记录所采用的版本。失败时回滚素材版本、交付记录、生产更新和任务完成，上传的私有对象保留供原执行重新提交。重复成功回调返回 `already_processed`，仍可追溯到原版本。

- `AssetItem` 在项目内按 `asset_key` 归并，保存类型与集、镜范围。候选槽位产生各自的 `AssetVersion`。版本的 `upload` 提供存储桶、对象键、大小、类型、生成执行与槽位。
- 工作台查询素材时按 `AssetItem.project_id` 限定项目范围。通过 `AssetVersion.upload__execution__task_id` 查某个任务的全部实际产物，通过 `versionId` 定位具体版本。采用标识从生产记录与固定输入推导。
- `episode_edit` 交付固定槽位为 `video`、`subtitles`、`timeline`。原声粗剪使用这三个槽位登记 MP4、WebVTT 和 JSON。每个 `EpisodeDelivery` 关联生成执行、所属分集和三份不可变素材版本。分集的 `deliveries` 保存已采用的三份 `{assetKey, kind, versionId}` 引用。

在运行 Compose 的环境中执行 `docker compose exec -T api pytest apps/backend/tests/test_storage.py`，使用真实 PostgreSQL 和 MinIO 验证签名上传、匿名访问拒绝、同槽不可覆盖、对象缺失或不符、跨执行和跨项目拦截，以及素材与交付的事务回滚。
