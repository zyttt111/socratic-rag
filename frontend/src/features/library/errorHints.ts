/** 导入错误码 → 用户可执行的修复建议（spec 15.8：失败时给建议，不展示堆栈）。 */

export const IMPORT_ERROR_HINTS: Record<string, string> = {
  UNSUPPORTED_FORMAT: "目前支持 EPUB 与通过 Calibre 转换的 MOBI。文件如果是 ZIP 但缺少标准的 EPUB 声明，请用 Calibre 重新导出后再上传。",
  INVALID_EPUB: "文件的 EPUB 结构不完整。可以尝试用 Calibre 打开并重新导出，再上传新文件。",
  EMPTY_DOCUMENT: "这本书解析后没有正文段落，请确认文件内容后更换版本。",
  ZIP_PATH_TRAVERSAL: "文件包含不安全的内部路径，已拒绝导入，请更换可信来源的文件。",
  ZIP_LIMIT_EXCEEDED: "文件解压后超过安全上限，请压缩图片或拆分后重试。",
  DUPLICATE_DOCUMENT: "该文件已在书库中。",
  CONVERTER_UNAVAILABLE: "MOBI 导入需要 Calibre：请安装 Calibre 并把 ebook-convert 路径配置到 CALIBRE_CONVERTER_PATH 后重试。EPUB 导入不受影响。",
  CONVERSION_FAILED: "Calibre 转换失败：请确认文件是未损坏的 MOBI，或调大 CONVERSION_TIMEOUT_SECONDS 后重试。",
  DRM_PROTECTED: "该文件带 DRM 保护，已拒绝导入；本应用不支持也不尝试破解 DRM。",
  UPLOAD_TOO_LARGE: "文件超过上传大小上限，请压缩或拆分后重试。",
  IMPORT_INTERRUPTED: "服务重启导致导入中断。文件仍在本地，直接点击重试即可。",
  INTERNAL_ERROR: "请查看本地日志排查后重试；日志编号见下方。",
};

export function importErrorHint(code: string | null): string {
  if (!code) {
    return "请稍后重试；如反复失败，请查看本地日志。";
  }
  return IMPORT_ERROR_HINTS[code] ?? "请稍后重试；如反复失败，请查看本地日志。";
}
