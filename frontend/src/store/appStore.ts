
// ============================================================
// GouNandi AI — Central Zustand Application Store
// ============================================================

import { create } from 'zustand';
import { LivestockAlert } from '../types/alerts';

export type AppTheme = 'light' | 'dark';
export type BackendStatus = 'online' | 'offline' | 'checking';

interface AppState {
  // Cow selection
  selectedCowId: string;
  setSelectedCowId: (cowId: string) => void;

  // Theme
  theme: AppTheme;
  toggleTheme: () => void;
  setTheme: (theme: AppTheme) => void;

  // Operation Mode
  isDemoMode: boolean;
  setDemoMode: (isDemo: boolean) => void;

  // Polling Controls
  pollingIntervalMs: number;
  setPollingIntervalMs: (ms: number) => void;
  isPollingPaused: boolean;
  togglePollingPaused: () => void;
  setPollingPaused: (paused: boolean) => void;

  // API Configuration
  apiBaseUrl: string;
  setApiBaseUrl: (url: string) => void;

  // Mobile Drawer
  isMobileDrawerOpen: boolean;
  setMobileDrawerOpen: (open: boolean) => void;

  // Connectivity
  backendStatus: BackendStatus;
  setBackendStatus: (status: BackendStatus) => void;
  lastSuccessfulSync: string | null;
  setLastSuccessfulSync: (isoTime: string | null) => void;
  lastErrorMessage: string | null;
  setLastErrorMessage: (msg: string | null) => void;

  // Real-time Alerts & Toast Popups
  activeAlerts: LivestockAlert[];
  setActiveAlerts: (alerts: LivestockAlert[]) => void;
  upsertActiveAlert: (alert: LivestockAlert) => void;
  removeActiveAlert: (alertId: string) => void;
  toastNotifications: LivestockAlert[];
  pushToastNotification: (alert: LivestockAlert) => void;
  dismissToastNotification: (alertId: string) => void;
  soundAlertsEnabled: boolean;
  setSoundAlertsEnabled: (enabled: boolean) => void;
}

const STORAGE_KEY_SETTINGS = 'smartlivestock_settings';

const PRODUCTION_API_URL =
  import.meta.env.VITE_API_BASE_URL?.trim().replace(/\/+$/, '') ||
  'https://gou-nandi.onrender.com';

// ============================================================
// INITIAL THEME
// ============================================================

function getInitialTheme(): AppTheme {
  const saved = localStorage.getItem(
    `${STORAGE_KEY_SETTINGS}_theme`
  );

  if (saved === 'dark' || saved === 'light') {
    return saved;
  }

  return 'light';
}

// ============================================================
// INITIAL API URL
// ============================================================

export function isPrivateOrLocalHost(hostname: string): boolean {
  if (!hostname) return true;
  if (
    hostname === 'localhost' ||
    hostname === '127.0.0.1' ||
    hostname === '0.0.0.0' ||
    hostname.endsWith('.local')
  ) {
    return true;
  }
  // Check private IPv4 ranges: 10.x.x.x, 192.168.x.x, 172.16-31.x.x
  if (/^10\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(hostname)) return true;
  if (/^192\.168\.\d{1,3}\.\d{1,3}$/.test(hostname)) return true;
  if (/^172\.(1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3}$/.test(hostname)) return true;
  return false;
}

function getInitialApiUrl(): string {
  const envUrl = import.meta.env.VITE_API_BASE_URL?.trim();

  // If in browser on localhost, LAN IP (e.g. 10.254.84.80), or port 8000/5173
  if (typeof window !== 'undefined') {
    const isLocal = isPrivateOrLocalHost(window.location.hostname);
    if (isLocal) {
      if (window.location.port === '5173' || window.location.port === '8000') {
        return '';
      }
      return `http://${window.location.hostname}:8000`;
    }
  }

  // Production: prioritize the environment variable if available
  if (envUrl && !envUrl.includes('localhost') && !envUrl.includes('127.0.0.1')) {
    return envUrl.replace(/\/+$/, '');
  }

  return PRODUCTION_API_URL;
}

// ============================================================
// INITIAL POLLING INTERVAL
// ============================================================

function getInitialPollingInterval(): number {
  const saved = localStorage.getItem(
    `${STORAGE_KEY_SETTINGS}_polling_interval`
  );

  const parsed = saved ? parseInt(saved, 10) : 2000;

  return [1000, 2000, 5000].includes(parsed)
    ? parsed
    : 2000;
}

// ============================================================
// ZUSTAND STORE
// ============================================================

export const useAppStore = create<AppState>((set, get) => {
  const initialTheme = getInitialTheme();

  // Apply theme immediately.
  if (typeof document !== 'undefined') {
    if (initialTheme === 'dark') {
      document.documentElement.classList.add('dark');
    } else {
      document.documentElement.classList.remove('dark');
    }
  }

  return {
    // Cow selection
    selectedCowId: 'COW-001',

    setSelectedCowId: (cowId) =>
      set({ selectedCowId: cowId }),

    // Theme
    theme: initialTheme,

    toggleTheme: () => {
      const current = get().theme;

      const next: AppTheme =
        current === 'dark' ? 'light' : 'dark';

      localStorage.setItem(
        `${STORAGE_KEY_SETTINGS}_theme`,
        next
      );

      if (typeof document !== 'undefined') {
        document.documentElement.classList.toggle(
          'dark',
          next === 'dark'
        );
      }

      set({ theme: next });
    },

    setTheme: (theme) => {
      localStorage.setItem(
        `${STORAGE_KEY_SETTINGS}_theme`,
        theme
      );

      if (typeof document !== 'undefined') {
        document.documentElement.classList.toggle(
          'dark',
          theme === 'dark'
        );
      }

      set({ theme });
    },

    // Operation Mode
    isDemoMode: false,

    setDemoMode: (isDemo) =>
      set({ isDemoMode: isDemo }),

    // Polling Controls
    pollingIntervalMs: getInitialPollingInterval(),

    setPollingIntervalMs: (ms) => {
      localStorage.setItem(
        `${STORAGE_KEY_SETTINGS}_polling_interval`,
        String(ms)
      );

      set({ pollingIntervalMs: ms });
    },

    isPollingPaused: false,

    togglePollingPaused: () =>
      set((state) => ({
        isPollingPaused: !state.isPollingPaused,
      })),

    setPollingPaused: (paused) =>
      set({ isPollingPaused: paused }),

    // API Configuration
    apiBaseUrl: getInitialApiUrl(),

    setApiBaseUrl: (url) => {
      const clean = url.trim().replace(/\/+$/, '');

      if (!import.meta.env.PROD) {
        localStorage.setItem(
          `${STORAGE_KEY_SETTINGS}_api_url`,
          clean
        );
      } else if (clean.startsWith('https://') && !clean.includes('localhost') && !clean.includes('127.0.0.1')) {
        localStorage.setItem(
          `${STORAGE_KEY_SETTINGS}_api_url`,
          clean
        );
      }

      set({ apiBaseUrl: clean });
    },

    // Mobile Drawer
    isMobileDrawerOpen: false,

    setMobileDrawerOpen: (open) =>
      set({ isMobileDrawerOpen: open }),

    // Connectivity
    backendStatus: 'checking',

    setBackendStatus: (status) =>
      set({ backendStatus: status }),

    lastSuccessfulSync: null,

    setLastSuccessfulSync: (isoTime) =>
      set({ lastSuccessfulSync: isoTime }),

    lastErrorMessage: null,

    setLastErrorMessage: (msg) =>
      set({ lastErrorMessage: msg }),

    // Real-time Alerts & Toast Popups
    activeAlerts: [],

    setActiveAlerts: (alerts) =>
      set({ activeAlerts: alerts }),

    upsertActiveAlert: (alert) =>
      set((state) => {
        const exists = state.activeAlerts.some((a) => a.id === alert.id);
        const next = exists
          ? state.activeAlerts.map((a) => (a.id === alert.id ? alert : a))
          : [alert, ...state.activeAlerts];
        return { activeAlerts: next };
      }),

    removeActiveAlert: (alertId) =>
      set((state) => ({
        activeAlerts: state.activeAlerts.filter((a) => a.id !== alertId),
        toastNotifications: state.toastNotifications.filter((t) => t.id !== alertId),
      })),

    toastNotifications: [],

    pushToastNotification: (alert) =>
      set((state) => {
        if (state.toastNotifications.some((t) => t.id === alert.id)) {
          return state;
        }
        return {
          toastNotifications: [alert, ...state.toastNotifications].slice(0, 4),
        };
      }),

    dismissToastNotification: (alertId) =>
      set((state) => ({
        toastNotifications: state.toastNotifications.filter((t) => t.id !== alertId),
      })),

    soundAlertsEnabled:
      typeof localStorage === 'undefined'
        ? true
        : localStorage.getItem(`${STORAGE_KEY_SETTINGS}_sound_alerts`) !== 'false',

    setSoundAlertsEnabled: (enabled) => {
      if (typeof localStorage !== 'undefined') {
        localStorage.setItem(`${STORAGE_KEY_SETTINGS}_sound_alerts`, String(enabled));
      }
      set({ soundAlertsEnabled: enabled });
    },
  };
});
