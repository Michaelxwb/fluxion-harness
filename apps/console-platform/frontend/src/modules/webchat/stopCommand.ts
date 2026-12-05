/** WebChat 的文本停止命令：与企微 `/stop` 等价，复用同一个停止控制器。 */

export const STOP_COMMAND = '/stop';

export type ComposerPrimary = 'STOP' | 'SEND';

export function isStopCommand(text: string): boolean {
  return text.trim() === STOP_COMMAND;
}

/** 主操作分流：活跃 Run 下输入 `/stop` 等价于点停止按钮，否则正常发送。 */
export function composerPrimaryAction(input: {
  text: string;
  runActive: boolean;
}): ComposerPrimary {
  return input.runActive && isStopCommand(input.text) ? 'STOP' : 'SEND';
}
