interface ObjectStorage {
  list(path: string, options: { limit: number; search: string }): Promise<{
    data: Array<{ name: string }> | null
    error: unknown | null
  }>
  update(path: string, file: Blob, options: { contentType: string | undefined }): Promise<{
    data: { id: string; path: string; fullPath: string } | null
    error: unknown | null
  }>
}

export function replaceExistingFile(
  storage: ObjectStorage,
  path: string,
  file: Blob,
): Promise<{ data: { id: string; path: string; fullPath: string } | null; error: unknown | null }>
