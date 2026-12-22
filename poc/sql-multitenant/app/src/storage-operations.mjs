export async function replaceExistingFile(storage, path, file) {
  const separator = path.lastIndexOf('/')
  const folder = separator < 0 ? '' : path.slice(0, separator)
  const name = separator < 0 ? path : path.slice(separator + 1)
  const { data: matches, error } = await storage.list(folder, {
    limit: 100,
    search: name,
  })
  if (error) return { data: null, error }
  if (!matches?.some((entry) => entry.name === name)) {
    const denied = new Error(
      'Replace failed: the file does not exist, or Row Level Security hides it from this user'
    )
    denied.name = 'PermissionDeniedError'
    return { data: null, error: denied }
  }

  return storage.update(path, file, {
    contentType: file.type || undefined,
  })
}
