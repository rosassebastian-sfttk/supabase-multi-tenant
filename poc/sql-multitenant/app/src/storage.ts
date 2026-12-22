import type { ProjectConfig } from './types'
import { getClient } from './supabase'
import { PermissionDeniedError } from './errors'
import { replaceExistingFile } from './storage-operations.mjs'

export interface StorageFile {
  name: string
  /** Folders come back without an id. */
  id?: string | null
  updated_at?: string
  created_at?: string
  metadata?: {
    size?: number
    mimetype?: string
    cacheControl?: string
    lastModified?: string
  } | null
}

export interface BucketMember {
  user_id: string
  role: string
}

export function isFolder(file: StorageFile): boolean {
  return !file.id
}

export async function listFiles(project: ProjectConfig, prefix = '') {
  return getClient(project)
    .storage.from(project.bucket)
    .list(prefix, {
      limit: 100,
      offset: 0,
      sortBy: { column: 'name', order: 'asc' },
    })
}

/** Upload a new object. Fails if the path already exists (use replaceFile to overwrite). */
export async function uploadFile(project: ProjectConfig, path: string, file: File) {
  return getClient(project)
    .storage.from(project.bucket)
    .upload(path, file, {
      contentType: file.type || undefined,
      upsert: false,
    })
}

/** Overwrite an existing object. Needs UPDATE permission on that object. */
export async function replaceFile(project: ProjectConfig, path: string, file: File) {
  return replaceExistingFile(getClient(project).storage.from(project.bucket), path, file)
}

/** Rename an object by copying it to a new path and removing the old one.
 *  Storage has no native rename, so this downloads and re-uploads through the browser.
 */
export async function renameFile(project: ProjectConfig, oldPath: string, newPath: string) {
  const { data: blob, error: downloadError } = await downloadFile(project, oldPath)
  if (downloadError || !blob)
    return { data: null, error: downloadError ?? new Error('Download failed') }

  const file = new File([blob], newPath.split('/').pop() ?? newPath, {
    type: blob.type || 'application/octet-stream',
  })

  const { data: uploadData, error: uploadError } = await uploadFile(project, newPath, file)
  if (uploadError) return { data: null, error: uploadError }

  const { error: removeError } = await removeFile(project, oldPath)
  if (removeError) return { data: null, error: removeError }

  return { data: uploadData, error: null }
}

export async function downloadFile(project: ProjectConfig, path: string) {
  // Use a fresh signed URL for the download: it avoids auth header issues
  // and defeats any browser cache of the object.
  const { data: signed, error: signError } = await createSignedUrl(project, path, 60)
  if (signError || !signed?.signedUrl) {
    return { data: null, error: signError ?? new Error('Could not create signed URL') }
  }

  try {
    const response = await fetch(signed.signedUrl, { cache: 'no-store' })
    if (!response.ok) {
      return { data: null, error: new Error(`Download failed: ${response.status}`) }
    }
    const blob = await response.blob()
    return { data: blob, error: null }
  } catch (error) {
    return { data: null, error: error instanceof Error ? error : new Error(String(error)) }
  }
}

/** Signed URL: opens without any key until it expires. */
export async function createSignedUrl(project: ProjectConfig, path: string, expiresInSeconds = 60) {
  return getClient(project).storage.from(project.bucket).createSignedUrl(path, expiresInSeconds)
}

/** Storage answers a blocked remove with success and an empty list, so zero removed objects is a denial. */
export async function removeFile(project: ProjectConfig, path: string) {
  const { data, error } = await getClient(project).storage.from(project.bucket).remove([path])
  if (error) return { data: null, error }
  if (!data || data.length === 0) {
    return {
      data: null,
      error: new PermissionDeniedError(
        'Remove deleted 0 objects: the file does not exist, or you are not allowed to delete it'
      ),
    }
  }
  return { data, error: null }
}

/** Memberships of the project's bucket that this user can see (members see their bucket's members). */
export async function listBucketMembers(project: ProjectConfig) {
  return getClient(project)
    .from('storage_bucket_members')
    .select('user_id,role')
    .eq('bucket_id', project.bucket)
    .order('user_id')
}

export async function changeMemberRole(project: ProjectConfig, userId: string, role: string) {
  const { data, error } = await getClient(project)
    .from('storage_bucket_members')
    .update({ role })
    .eq('bucket_id', project.bucket)
    .eq('user_id', userId)
    .select('user_id,role')
  if (error) return { data: null, error }
  if (!data || data.length === 0) {
    return {
      data: null,
      error: new PermissionDeniedError(
        'Role change updated 0 rows: only a bucket admin can change another member, and nobody can change their own membership'
      ),
    }
  }
  return { data: data[0], error: null }
}
