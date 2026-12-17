import type { ProjectConfig } from './types'
import { getClient } from './supabase'

export interface TenantRecord {
  id: string
  owner_id: string
  project_id: string
  payload: string
}

export async function listRecords(project: ProjectConfig) {
  const client = getClient(project)
  return client
    .from('tenant_owned_records')
    .select('id,owner_id,project_id,payload')
    .order('id', { ascending: false })
    .limit(50)
}

export async function insertRecord(project: ProjectConfig, payload: string, ownerId: string) {
  const client = getClient(project)
  return client
    .from('tenant_owned_records')
    .insert({ project_id: project.id, payload, owner_id: ownerId })
    .select('id,owner_id,project_id,payload')
    .single()
}

export async function updateRecord(project: ProjectConfig, id: string, payload: string) {
  const client = getClient(project)
  return client
    .from('tenant_owned_records')
    .update({ payload })
    .eq('id', id)
    .select('id,owner_id,project_id,payload')
    .single()
}

export async function deleteRecord(project: ProjectConfig, id: string) {
  const client = getClient(project)
  return client.from('tenant_owned_records').delete().eq('id', id)
}
