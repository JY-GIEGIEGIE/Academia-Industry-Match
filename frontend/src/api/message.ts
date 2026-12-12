import { ApiError } from './error'

export function apiMessage(error: unknown, fallback = '操作失败，请稍后重试。') {
  if (!(error instanceof ApiError)) return fallback
  switch (error.code) {
    case 41301:
      return 'PDF 不能超过 10 MB。'
    case 41501:
      return '请选择 PDF 文件。'
    case 50201:
      return '外部服务暂不可用，请稍后重试。'
    case 40901:
      return '记录已变更，请刷新后再试。'
    case 50301:
      return error.httpStatus ? '服务暂不可用，请稍后重试。' : '无法连接服务，请检查网络。'
    case 40301:
      return '当前账号无权执行此操作。'
    case 40401:
      return '未找到记录或服务尚未开放。'
    case 40501:
      return '服务尚未开放。'
    case 42201:
      if (
        /encrypted|scanned|unreadable|corrupt pdf|invalid pdf|insufficient extractable text|no pages/i.test(
          error.message,
        )
      ) {
        return '无法读取此 PDF（可能已加密、损坏、为扫描版或可提取文字不足）。请改用 DOI 导入或手动填写。'
      }
      return /[\u3400-\u9fff]/.test(error.message) ? error.message : '请检查填写内容和格式。'
    default:
      return fallback
  }
}
