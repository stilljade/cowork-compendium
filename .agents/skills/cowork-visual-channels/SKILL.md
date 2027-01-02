---
name: cowork-visual-channels
description: 共事录图像/视频生成通道、ChatGPT Web 切档断言、Google Flow、visual_spec、VISUAL-PASS 与 auth_or_captcha 停手规程。
---

# 共事录视觉与浏览器通道规程

## 1. 浏览器唯一通道（所有受管成员）
- 页面访问、前端测试与截屏一律走 `ego-browser`（执行前先跑 `ego-browser skill`）；CLI 受限时仅回退 EGO MCP，均不可用立即停手报告。
- 严禁直接启动或接管 Chrome、Playwright、Puppeteer 或 Selenium；客户端通过工具钩子与浏览器策略拦截绕行。

## 2. 图像与视频通道路由
实时路由、默认模型、档位与开关均以 `config/team.json` 的 `channel_routing`、`members.chatgpt_web.web` 与 `members.google_flow.web` 为唯一真源（由驱动脚本自动读取校验）：
- **`image`**：首选 `chatgpt_web`（默认 `gpt-5` / `medium`、`fast_mode=false`；复杂多图一致性与精修 `image_complex` 为 `gpt-5-pro` / `medium`；快速草图 `image_draft` 为 `gpt-5` / `medium`；自动封顶 `high`，`xhigh`/`max` 须 Maintainer 当次明确同意）。另可选 `google_flow`（生图默认 `imagen-4` / `high`、`fast_mode=false`）作为直接选择。
- **`video`**：首选 `google_flow`（视频默认 `veo-3-flash` / `medium`、`fast_mode=false`），另可选 `chatgpt_web`（`video_fallback` 为 `gpt-5` / `medium`）作为直接选择。
- 严禁调用内置 `image-generator` 替代配置的视觉通道。

## 3. 切档断言与不可降级红线
- 驱动视觉通道时，发送前必须强制切换并回读断言模型、思考档位与 `Fast` 开关，断言不匹配立即拒绝发送。
- 遇到登录失效、验证码或人工验证（`auth_or_captcha`）时，立即停手保留现场并报告 Maintainer；**图片与视频任务均禁止静默降级或私自切通道**。

## 4. 视觉双绿灯与交付回执
- 派单前优先使用 `pack-context` 打包最小上下文，并配跨家族只读复核。
- 前端与视觉任务须先定 `visual_spec.md`，产出实机渲染截图经独立多模态跨家族审者给出 `VISUAL-PASS` 后方可总装交付。
- 图片和视频交付除任务卡、日志、复核与校验凭据外，须附与作者家族、任务编号及冻结文件 SHA-256 匹配的 Web 回执。
