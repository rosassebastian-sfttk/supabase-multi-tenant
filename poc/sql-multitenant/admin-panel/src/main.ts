import './style.css'
import { AdminApiClient } from './api'
import { readConfig } from './config'
import { AdminPanel } from './ui'

const root = document.getElementById('app')
if (!root) throw new Error('Missing #app element')

const config = readConfig()
const panel = new AdminPanel({
  api: new AdminApiClient({ baseUrl: config.apiUrl }),
  config,
  root,
})
void panel.start()
