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
    return new URL(target, origin).pathname === currentPath
  } catch {
    return false
  }
}
