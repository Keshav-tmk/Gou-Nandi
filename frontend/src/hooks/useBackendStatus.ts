// ============================================================
// SmartLivestock AI — Backend Health & Status Hook
// ============================================================

import { useEffect, useState, useCallback, useRef } from 'react';
import { useAppStore } from '../store/appStore';
import { apiClient } from '../services/apiClient';
import { HealthResponse } from '../types/api';

export function useBackendStatus() {
  const { apiBaseUrl, backendStatus, setBackendStatus, setLastErrorMessage } = useAppStore();
  const [healthData, setHealthData] = useState<HealthResponse | null>(null);
  const [isChecking, setIsChecking] = useState(false);
  const isMounted = useRef(true);
  const statusRef = useRef(backendStatus);
  statusRef.current = backendStatus;

  const checkHealth = useCallback(async () => {
    setIsChecking(true);
    try {
      const data = await apiClient.get<HealthResponse>('/health', { timeoutMs: 4000 });
      if (!isMounted.current) return;
      if (data && (data.status === 'healthy' || data.status === 'ok' || data.api_online === true)) {
        setHealthData(data);
        setBackendStatus('online');
        setLastErrorMessage(
          data.database_available === false
            ? `Database unavailable: ${data.database_error || 'error'}`
            : null
        );
      } else {
        setBackendStatus('offline');
      }
    } catch (err: any) {
      if (!isMounted.current) return;
      setBackendStatus('offline');
      setLastErrorMessage(err.message || 'API Unreachable');
      setHealthData(null);
    } finally {
      if (isMounted.current) {
        setIsChecking(false);
      }
    }
  }, [setBackendStatus, setLastErrorMessage]);

  useEffect(() => {
    isMounted.current = true;
    let timerId: ReturnType<typeof setTimeout> | null = null;

    const schedule = async () => {
      await checkHealth();
      if (!isMounted.current) return;
      // Retry faster (5s) when recovering from backend outage; normal cadence (15s) when online
      const nextDelay = statusRef.current === 'offline' ? 5000 : 15000;
      timerId = setTimeout(schedule, nextDelay);
    };

    schedule();

    return () => {
      isMounted.current = false;
      if (timerId) clearTimeout(timerId);
    };
  }, [checkHealth, apiBaseUrl]);

  return {
    status: backendStatus,
    isOnline: backendStatus === 'online',
    databaseAvailable: healthData?.database_available ?? null,
    isChecking,
    healthData,
    checkHealth,
  };
}

