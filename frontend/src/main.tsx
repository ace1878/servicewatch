import { createRoot } from 'react-dom/client'
import { Dashboard } from './Dashboard'
import { demo } from './demo'
import './style.css'

createRoot(document.getElementById('root')!).render(<Dashboard source={demo}/>)
