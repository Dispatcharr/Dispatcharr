import { useEffect, useCallback } from 'react';
import useBrowserStorage from './useBrowserStorage';

export const TABLE_DENSITY_KEY = 'dispatcharr_table_density';
const validDensity = (value) => ['default', 'compact', 'large'].includes(value);

const useTablePreferences = () => {
  const [preferences, setPreferences] = useBrowserStorage(
    'table-preferences', { headerPinned: false }, { sync: true }
  );
  // Keep legacy local density untouched for rollback, but never activate it.
  const [storedDensity, setStoredDensity] = useBrowserStorage(
    TABLE_DENSITY_KEY, 'default', { storage: 'session', sync: true }
  );
  const headerPinned = preferences?.headerPinned ?? false;
  const tableSize = validDensity(storedDensity) ? storedDensity : 'default';

  // Preserve the established preference event for existing integrations.
  useEffect(() => {
    const receive = ({ detail = {} }) => {
      if (detail.headerPinned !== undefined) {
        setPreferences((previous) => ({ ...previous, headerPinned: detail.headerPinned }));
      }
      if (validDensity(detail.tableSize)) setStoredDensity(detail.tableSize);
    };
    window.addEventListener('table-preferences-changed', receive);
    return () => window.removeEventListener('table-preferences-changed', receive);
  }, [setPreferences, setStoredDensity]);

  const setHeaderPinned = useCallback((value) => {
    setPreferences((previous) => ({ ...previous, headerPinned: value }));
    window.dispatchEvent(new CustomEvent('table-preferences-changed', {
      detail: { headerPinned: value },
    }));
  }, [setPreferences]);

  const setTableSize = useCallback((value) => {
    if (!validDensity(value)) return;
    setStoredDensity(value);
    window.dispatchEvent(new CustomEvent('table-preferences-changed', {
      detail: { tableSize: value },
    }));
  }, [setStoredDensity]);

  return { headerPinned, setHeaderPinned, tableSize, setTableSize };
};

export default useTablePreferences;
