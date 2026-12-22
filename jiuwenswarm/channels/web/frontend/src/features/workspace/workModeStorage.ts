import type { WorkMode } from './projectTypes';

const WORK_MODE_STORAGE_KEY = 'jiuwenswarm_work_mode';
const DEFAULT_WORK_MODE: WorkMode = 'work';

function isExplicitWorkMode(value: string | null | undefined): value is WorkMode {
  return value === 'code' || value === 'design';
}

export function readStoredWorkMode(): WorkMode {
  if (typeof window === 'undefined') return DEFAULT_WORK_MODE;
  try {
    // P2-14 T2.5a（方案 C）：URL query（?workMode=code）作为最高优先级，
    // 绕开 dev web 折叠侧栏下不可达的 workMode 切换菜单入口。
    const queryMode = new URLSearchParams(window.location.search).get('workMode');
    if (isExplicitWorkMode(queryMode)) return queryMode;
    const stored = window.localStorage.getItem(WORK_MODE_STORAGE_KEY);
    return isExplicitWorkMode(stored) ? stored : DEFAULT_WORK_MODE;
  } catch {
    return DEFAULT_WORK_MODE;
  }
}

export function persistWorkMode(workMode: WorkMode): void {
  if (typeof window === 'undefined') return;
  try {
    window.localStorage.setItem(WORK_MODE_STORAGE_KEY, workMode);
  } catch {
    // Storage can be unavailable in private, restricted, or embedded contexts.
  }
}
