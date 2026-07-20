import { createRouter, createWebHistory } from 'vue-router'
import Overview from './pages/Overview.vue'
import Site from './pages/Site.vue'
import Brews from './pages/Brews.vue'
import Jobs from './pages/Jobs.vue'
import ConfigPage from './pages/Config.vue'

// BASE_URL is '/mgr-dash/' (Vite `base`), so all routes resolve under that prefix and
// nginx/Flask serve the SPA shell + assets correctly.
export const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  routes: [
    { path: '/', name: 'overview', component: Overview },
    { path: '/site', name: 'site', component: Site },
    { path: '/brews', name: 'brews', component: Brews },
    { path: '/jobs', name: 'jobs', component: Jobs },
    { path: '/config', name: 'config', component: ConfigPage },
  ],
})
