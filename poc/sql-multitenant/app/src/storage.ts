import type { ProjectConfig } from './types'
import { getClient } from './supabase'

export interface StorageFile {
  name: string
  id?: string
  updated_at?: string
  created_at?: string
  metadata?: {
    size?: number
    mimetype?: string
    cacheControl?: string
    lastModified?: string
  }
}

export async function listFiles(project: ProjectConfig, prefix?: string) {
  const client = getClient(project)
  return client.storage.from(project.bucket).list(prefix, {
    limit: 100,
    offset: 0,
    sortBy: { column: 'name', order: 'asc' },
  })
}

export async function uploadFile(
  project: ProjectConfig,
  path: string,
  file: File,
  options?: { upsert?: boolean }
) {
  const client = getClient(project)
  return client.storage.from(project.bucket).upload(path, file, {
    contentType: file.type,
    upsert: options?.upsert ?? true,
  })
}

export async function downloadFile(project: ProjectConfig, path: string) {
  const client = getClient(project)
  return client.storage.from(project.bucket).download(path)
}

export function getPublicUrl(project: ProjectConfig, path: string) {
  const client = getClient(project)
  return client.storage.from(project.bucket).getPublicUrl(path)
}

export async function removeFile(project: ProjectConfig, path: string) {
  const client = getClient(project)
  return client.storage.from(project.bucket).remove([path])
}
