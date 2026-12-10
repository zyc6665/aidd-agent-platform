/**
 * 判断两个地址是否指向同一个页面（忽略 query / hash）。
 * 用于返回按钮：同路由仅 query 不同的交接跳转不能走 router.back()。
 */
export function isSamePath(
  target: string,
  currentPath: string,
  origin: string = window.location.origin
): boolean {
  try {
    return normalizePath(new URL(target, origin).pathname) === normalizePath(currentPath)
  } catch {
    return false
  }
}

/** 统一尾斜杠，避免 `/tools/` 与 `/tools` 被当成两个页面；根路径 `/` 保持不变。 */
function normalizePath(path: string): string {
  return path.length > 1 ? path.replace(/\/+$/, '') : path
}
