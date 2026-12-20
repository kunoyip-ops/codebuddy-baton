# Security / 安全说明

Run only in trusted directories and under an account with the minimum permissions needed. The CLI inherits local permissions and environment. Its project settings, plugins and tools may affect execution. The workspace list controls starting directories only. Use OS isolation for untrusted work.

Only permission requests forwarded by the CLI reach Baton. Review each operation, path and payload. Never add permission bypass flags. Treat model output as untrusted. Tasks and project context can reach the configured provider. Do not put secrets in prompts or logs.

Report vulnerabilities privately to the repository owner through GitHub private vulnerability reporting if enabled. Otherwise request a private contact without posting exploit details. Include affected versions and a redacted reproduction.

仅在可信目录和最小权限账户下运行。CLI 继承环境变量和系统权限，项目配置、插件及工具会影响执行。工作区只限制启动目录。处理不可信项目请使用系统隔离。

只有 CLI 转发的审批请求才会弹窗。请核对操作、路径、参数，不启用跳过审批的选项。模型输出不可信，任务及项目上下文可能发送给模型服务商。请勿在提示词和日志中包含密钥。

如仓库开启 GitHub 私密漏洞报告，请私下提交受影响版本和脱敏复现步骤。否则先向维护者索取私下联系方式，不要公开漏洞细节。
