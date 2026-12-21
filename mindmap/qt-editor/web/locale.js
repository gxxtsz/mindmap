// Crepe 的悬浮工具条、顶部栏、斜杠菜单及各块操作共用这批文案。
export const locale = {
  'common.confirm': '确认', 'placeholder.text': '开始写作，输入 / 插入内容',
  'format.bold': '加粗', 'format.italic': '斜体', 'format.strikethrough': '删除线',
  'format.inlineCode': '行内代码', 'format.inlineMath': '行内公式', 'format.link': '链接',
  'block.paragraph': '正文', 'block.quote': '引用', 'block.divider': '分隔线',
  'block.bulletList': '无序列表', 'block.orderedList': '有序列表', 'block.taskList': '任务列表',
  'block.image': '图片', 'block.table': '表格', 'block.codeBlock': '代码块', 'block.mathBlock': '公式块',
  'slashMenu.textGroup': '文本', 'slashMenu.listGroup': '列表', 'slashMenu.advancedGroup': '高级',
  'slashMenu.componentGroup': '组件', 'slashMenu.text': '正文', 'slashMenu.bulletList': '无序列表',
  'slashMenu.orderedList': '有序列表', 'slashMenu.taskList': '任务列表', 'slashMenu.codeBlock': '代码块',
  'slashMenu.math': '公式', 'blockHandle.add': '添加内容',
  'link.placeholder': '粘贴链接', 'link.copy': '复制链接', 'link.edit': '编辑链接', 'link.remove': '移除链接',
  'image.upload': '选择图片', 'image.uploadFile': '选择本地图片',
  'image.pasteLink': '或粘贴链接', 'image.caption': '添加图片说明',
  'code.searchLanguage': '搜索语言', 'code.noResult': '没有匹配项', 'code.noLanguage': '纯文本',
  'code.copy': '复制', 'code.edit': '编辑', 'code.hide': '隐藏', 'code.preview': '预览',
  'code.previewLoading': '正在加载…', 'table.addRow': '添加行', 'table.addColumn': '添加列',
  'table.deleteRow': '删除行', 'table.deleteColumn': '删除列', 'table.alignLeft': '左对齐',
  'table.alignCenter': '居中对齐', 'table.alignRight': '右对齐',
}
for (let level = 1; level <= 6; level++) locale['block.heading' + level] = '标题 ' + level
