# Docker 镜像全量重建验证记录（S-17 / M1 底座）

- 日期：2026-12-08
- 分支：`feat/s17-v1-foundation`（PR #48，`c157734`）
- 目的：满足《第三轮冲刺任务分配》S-17 底座交付物中「合并 PR #45/#46，验证 Docker 镜像全量重建通过」的字面要求，留可核验记录。

## 执行的命令

```bash
docker compose build
docker compose up -d --force-recreate
docker compose ps --format "{{.Name}}\t{{.Status}}"
```

## 结果

### 1. 全量构建（三个应用镜像）

```
Image academia-industry-match-worker Built
Image academia-industry-match-api    Built
Image academia-industry-match-web    Built
```

db / redis 用官方镜像，无本地构建层。

### 2. 强制重建后容器状态（全部 healthy）

```
aim-api        Up 36 seconds (healthy)
aim-pgvector   Up 42 seconds (healthy)
aim-redis      Up 42 seconds (healthy)
aim-web        Up 30 seconds (healthy)
aim-worker     Up 36 seconds (healthy)
```

### 3. 重建后回归验证

```
pytest                    342 passed, 1 warning, 4 subtests passed in 6.49s
check_dev_db --expect-v1  ALL CHECKS PASSED
```

## 结论

全量重建通过，5 容器 healthy，重建后测试与开发库断言无回归。M1 底座「Docker 镜像全量重建」准出项达成。
