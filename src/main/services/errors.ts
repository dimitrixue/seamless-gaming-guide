export class UserError extends Error {}
export function statusError(status: number): UserError {
  const messages: Record<number, string> = {
    400: '请求被拒绝，请检查图片或稍后重试。', 401: 'API Key 无效，请在设置中重新配置。',
    402: 'DeepSeek 账户余额不足，请前往官方控制台查看。', 403: '当前密钥没有访问权限。',
    413: '图片请求过大，请导入较小的截图。', 422: 'API 无法处理该图片或参数。',
    429: '请求过于频繁或额度受限，请稍后手动重试。'
  };
  return new UserError(messages[status] ?? (status >= 500 ? 'DeepSeek 服务暂时不可用，请稍后手动重试。' : 'DeepSeek 请求失败，请稍后重试。'));
}
export function safeError(error: unknown): string {
  return error instanceof UserError ? error.message : '操作未完成，请重试；如仍失败，请检查文件或网络连接。';
}
