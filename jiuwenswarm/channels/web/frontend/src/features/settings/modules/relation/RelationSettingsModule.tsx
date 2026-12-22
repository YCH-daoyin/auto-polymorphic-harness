import { useSettingsServices } from '../../services/SettingsServicesProvider';
import { RelationPanel } from './RelationPanel';

/**
 * 关系层设置模块包装：设置页 custom item 的 render 只给 { disabled }，
 * 真正面板需要 isConnected —— 通过 useSettingsServices 桥接（与个人上下文/归档模块同模式）。
 */
export function RelationSettingsModule() {
  const { isConnected } = useSettingsServices();
  return <RelationPanel isConnected={isConnected} />;
}
