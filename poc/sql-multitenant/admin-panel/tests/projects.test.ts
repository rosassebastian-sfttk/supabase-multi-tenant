import { describe, expect, it } from 'vitest'
import { abbreviateKey, currentStep, hasActiveProject, progressSummary, slugify, validateNewProject } from '../src/projects'
import { project, readyProject } from './helpers'

describe('slugify', () => {
  it('builds an ID that matches the contract from a name', () => {
    expect(slugify('Project E')).toBe('project-e')
    expect(slugify('  Año Nuevo: Ñandú!! ')).toBe('ano-nuevo-nandu')
    expect(slugify('---')).toBe('')
    expect(slugify('x'.repeat(80))).toHaveLength(48)
    expect(slugify('a'.repeat(47) + ' b')).not.toMatch(/-$/)
  })
})

describe('validateNewProject', () => {
  const known = [readyProject({ id: 'poc-a', name: 'Project A' }), project({ id: 'poc-x', name: 'X' })]

  it('accepts a valid ID and name', () => {
    expect(validateNewProject('poc-e', 'Project E', known).errors).toEqual({})
  })

  it('explains an invalid ID and a missing name', () => {
    expect(validateNewProject('', 'n', known).errors.id).toMatch(/Enter a project ID/)
    expect(validateNewProject('Poc E', 'n', known).errors.id).toMatch(/lowercase letters/)
    expect(validateNewProject('poc_e', 'n', known).errors.id).toMatch(/lowercase letters/)
    expect(validateNewProject('-poc', 'n', known).errors.id).toMatch(/lowercase letters/)
    expect(validateNewProject('a'.repeat(49), 'n', known).errors.id).toMatch(/at most 48/)
    expect(validateNewProject('poc-e', '   ', known).errors.name).toMatch(/Enter a project name/)
    expect(validateNewProject('poc-e', 'x'.repeat(81), known).errors.name).toMatch(/at most 80/)
  })

  it('refuses the IDs reserved for the base projects', () => {
    for (const id of ['poc-a', 'poc-b', 'a', 'b']) {
      expect(validateNewProject(id, 'Whatever', []).errors.id).toMatch(/reserved/)
    }
  })

  it('refuses an existing ID with another name and recognises the same request as a repeat', () => {
    const conflict = validateNewProject('poc-x', 'Other name', known)
    expect(conflict.errors.id).toMatch(/already exists with the name "X"/)

    const repeat = validateNewProject('poc-x', 'X', known)
    expect(repeat.errors).toEqual({})
    expect(repeat.existing?.id).toBe('poc-x')
  })

  it('trims the values it sends', () => {
    expect(validateNewProject('  poc-e ', '  Project E  ', []).input).toEqual({ id: 'poc-e', name: 'Project E' })
  })
})

describe('progress helpers', () => {
  it('summarises progress and the step being worked on', () => {
    const creating = project()
    expect(progressSummary(creating)).toBe('2 of 8 steps')
    expect(currentStep(creating)).toBe('Connection pooler registration')
    expect(currentStep(readyProject())).toBeNull()
  })

  it('knows when anything is still being created', () => {
    expect(hasActiveProject([readyProject(), project({ state: 'queued' })])).toBe(true)
    expect(hasActiveProject([readyProject(), project({ state: 'failed' })])).toBe(false)
  })

  it('abbreviates long keys only', () => {
    expect(abbreviateKey('short')).toBe('short')
    const long = 'k'.repeat(100)
    expect(abbreviateKey(long)).toHaveLength(27)
  })
})
