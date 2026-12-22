import type { ProjectConfig } from './types'
import { getClient } from './supabase'
import { PermissionDeniedError } from './errors'

export interface TenantRecord {
  id: string
  owner_id: string
  project_id: string
  payload: string
}

const TABLE = 'tenant_owned_records'
const COLUMNS = 'id,owner_id,project_id,payload'

export async function listRecords(project: ProjectConfig) {
  return getClient(project).from(TABLE).select(COLUMNS).order('id', { ascending: false }).limit(50)
}

export async function insertRecord(project: ProjectConfig, payload: string, ownerId: string) {
  return getClient(project)
    .from(TABLE)
    .insert({ project_id: project.id, payload, owner_id: ownerId })
    .select(COLUMNS)
    .single()
}

/**
 * Row Level Security hides rows instead of failing, so an UPDATE or DELETE that matches nothing
 * returns success with zero rows. Ask for the affected rows back and treat zero as a denial.
 */
export async function updateRecord(project: ProjectConfig, id: string, payload: string) {
  const { data, error } = await getClient(project)
    .from(TABLE)
    .update({ payload })
    .eq('id', id)
    .select(COLUMNS)
  if (error) return { data: null, error }
  if (!data || data.length === 0) {
    return {
      data: null,
      error: new PermissionDeniedError(
        'Update changed 0 rows: the record does not exist, or Row Level Security hides it from this user'
      ),
    }
  }
  return { data: data[0], error: null }
}

export async function deleteRecord(project: ProjectConfig, id: string) {
  const { data, error } = await getClient(project).from(TABLE).delete().eq('id', id).select('id')
  if (error) return { data: null, error }
  if (!data || data.length === 0) {
    return {
      data: null,
      error: new PermissionDeniedError(
        'Delete removed 0 rows: the record does not exist, or Row Level Security hides it from this user'
      ),
    }
  }
  return { data: data[0], error: null }
}
