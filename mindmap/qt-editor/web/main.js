import { defaultHighlightStyle, HighlightStyle, syntaxHighlighting } from '@codemirror/language'
import { oneDark } from '@codemirror/theme-one-dark'
import { tags } from '@lezer/highlight'
import { Crepe } from '@milkdown/crepe'
import { setCodeMirrorTheme } from '@milkdown/crepe/feature/code-mirror'
import { editorViewCtx } from '@milkdown/kit/core'
import { uploadConfig } from '@milkdown/kit/plugin/upload'
import { locale } from './locale.js'
import { installTableLayout } from './table.js'
import { installToolbarOverflow } from './toolbar.js'

const assetPrefix = 'mindmap-asset:'
const imagePattern = /^mindmap-asset:([a-f0-9]{64})$/

// 复用 Crepe 已经加载的语言解析器，只调整浅底上的高亮颜色。
const lightCode = syntaxHighlighting(HighlightStyle.define([
  ...defaultHighlightStyle.specs,
  { tag: [tags.keyword, tags.meta], color: '#744597' },
  { tag: [tags.definition(tags.variableName), tags.function(tags.variableName),
    tags.definition(tags.propertyName)], color: '#205faa' },
  { tag: [tags.typeName, tags.namespace, tags.number], color: '#086963' },
  { tag: [tags.string, tags.special(tags.string)], color: '#9c442e' },
  { tag: tags.comment, color: '#596c83', fontStyle: 'italic' },
]))

// 只有本机 Qt 宿主提供的数据通道可以读写文档，网页不持有文件路径。
new QWebChannel(qt.webChannelTransport, channel => {
  const host = channel.objects.host
  start(host).catch(error => host.failed(String(error)))
})

async function start(host) {
  let epoch = 0
  let sequence = 0
  let applying = false
  let editable = false
  let composing = false
  let uploading = 0
  let timer
  let frame
  let headings = []
  let lastOutline = ''
  let lastPosition = ''
  let target = -1

  // 选择本地文件、剪贴板和拖放都由 Crepe 的上传插件转入这里。返回持久标识，
  // 临时预览地址只经 proxyDomURL 送到图片元素，永远不写入 Markdown。
  async function onUpload(file) {
    if (!editable) throw new Error('当前文档为只读模式')
    uploading++
    host.busy(composing, true)
    try {
      const encoded = await new Promise((resolve, reject) => {
        const reader = new FileReader()
        reader.onload = () => resolve(reader.result.split(',')[1])
        reader.onerror = () => reject(new Error('无法读取图片'))
        reader.readAsDataURL(file)
      })
      const key = await new Promise(resolve => host.addImage(encoded, resolve))
      if (!key) throw new Error('无法插入图片')
      return assetPrefix + key
    } finally {
      uploading--
      host.busy(composing, uploading > 0)
      scheduleCommit()
    }
  }

  const crepe = new Crepe({
    root: document.querySelector('#editor'),
    locale,
    ariaLabel: 'Markdown 文档正文',
    preserveSource: true,
    features: { [Crepe.Feature.TopBar]: true },
    featureConfigs: {
      [Crepe.Feature.ImageBlock]: {
        onUpload,
        proxyDomURL(src) {
          const match = imagePattern.exec(src)
          return match ? new Promise(resolve => host.getImage(match[1], resolve)) : ''
        },
      },
    },
  })

  // 截图工具有时会同时提供 HTML 和原始图片，优先走资源上传以保留图片字节。
  crepe.editor.config(ctx => ctx.update(uploadConfig.key, config => ({
    ...config, enableHtmlFileUploader: true,
  })))
  // stateUpdated 在每次事务后同步触发。光标移动和宿主回显不生成新版本，
  // 防抖仅延迟序列化，保存或切页随时可以取得本次按键形成的最新文档。
  crepe.on(listener => listener.stateUpdated((_, state, previous) => {
    if (!epoch || applying || !editable || state.doc.eq(previous.doc)) return
    sequence++
    host.dirty(epoch, sequence)
    scheduleCommit()
    scheduleOutline()
  }))
  await crepe.create()
  const view = crepe.editor.ctx.get(editorViewCtx)
  const closeMenu = installToolbarOverflow(view)
  installTableLayout(crepe, view, toolbarHeight)

  function snapshot() {
    if (composing || view.composing || uploading) return JSON.stringify({ busy: true })
    const images = new Set()
    view.state.doc.descendants(node => {
      if (node.type.name === 'image' || node.type.name === 'image-block') {
        const match = imagePattern.exec(node.attrs.src)
        if (match) images.add(match[1])
      }
    })
    return JSON.stringify({
      epoch, sequence, scroll: Math.round(scrollY),
      source: crepe.getMarkdown(), images: Array.from(images),
    })
  }

  function scheduleCommit() {
    clearTimeout(timer)
    if (!editable || uploading || composing) return
    timer = setTimeout(() => {
      if (view.composing) return scheduleCommit()
      if (editable && sequence) host.commit(snapshot())
    }, 180)
  }

  // 大纲和图片清单都取自 ProseMirror 语法树，代码块里的井号不会成为标题。
  // 大纲只传层级和文本，点击使用当前文档位置，重名、空标题也能精确定位。
  function refreshOutline() {
    frame = null
    headings = []
    const titles = []
    view.state.doc.descendants((node, pos) => {
      if (node.type.name !== 'heading') return
      headings.push(pos)
      titles.push([node.attrs.level, node.textContent])
    })
    const outline = JSON.stringify(titles)
    if (lastOutline !== outline) {
      lastOutline = outline
      host.headings(epoch, outline)
      lastPosition = ''
    }
    updatePosition()
  }
  function scheduleOutline() {
    if (!frame) frame = requestAnimationFrame(refreshOutline)
  }

  function toolbarHeight() {
    const bar = document.querySelector('.milkdown-top-bar')
    return bar && getComputedStyle(bar).position === 'sticky' ? bar.offsetHeight : 0
  }

  function headingTop(index) {
    return view.nodeDOM(headings[index])?.getBoundingClientRect().top ?? Infinity
  }

  function updatePosition() {
    if (!epoch) return
    const cutoff = toolbarHeight() + 22
    let low = 0
    let high = headings.length
    while (low < high) {
      const middle = (low + high) >> 1
      if (headingTop(middle) <= cutoff) low = middle + 1
      else high = middle
    }
    let active = headings.length ? Math.max(0, low - 1) : -1
    if (scrollY > 0 && scrollY + innerHeight >= document.documentElement.scrollHeight - 1)
      active = headings.length - 1
    // 短文档或末尾标题无法滚到顶端时保持点击的目标，直到下一次手动滚动。
    if (target >= 0 && target < headings.length) active = target
    const scroll = Math.round(scrollY)
    const position = scroll + '/' + active
    if (lastPosition !== position) {
      lastPosition = position
      host.position(epoch, scroll, active)
    }
  }

  host.jump.connect(index => {
    if (index < 0 || index >= headings.length) return
    closeMenu()
    target = index
    scrollTo(0, scrollY + headingTop(index) - toolbarHeight() - 12)
    updatePosition()
  })
  addEventListener('scroll', () => {
    if (target >= 0 && lastPosition !== Math.round(scrollY) + '/' + target) target = -1
    updatePosition()
  })
  new ResizeObserver(updatePosition).observe(view.dom)
  view.dom.addEventListener('compositionstart', () => {
    composing = true
    clearTimeout(timer)
    host.busy(true, uploading > 0)
  }, true)
  view.dom.addEventListener('compositionend', () => {
    composing = false
    host.busy(false, uploading > 0)
    scheduleCommit()
  }, true)

  document.addEventListener('keydown', event => {
    if (event.ctrlKey && !event.shiftKey && event.key.toLowerCase() === 's') {
      event.preventDefault()
      if (!event.repeat) host.requestSave()
    }
  }, true)

  function editMode(value) {
    closeMenu()
    editable = value
    document.body.classList.toggle('readonly', !value)
    crepe.setReadonly(!value)
  }
  // 切换主题只重配已挂载的代码块，无需重新加载文档或清空编辑历史。
  function theme(dark) {
    document.body.classList.toggle('dark', dark)
    crepe.editor.action(setCodeMirrorTheme(dark ? oneDark : lightCode))
  }
  host.editMode.connect(editMode)
  host.theme.connect(theme)
  host.documentText.connect((version, source, scroll, writable, dark) => {
    applying = true
    try {
      clearTimeout(timer)
      epoch = version
      sequence = 0
      lastPosition = lastOutline = ''
      target = -1
      theme(dark)
      editMode(writable)
      crepe.setMarkdown(source, { addToHistory: false, origin: 'host' })
      if (version === 1 && writable && document.hasFocus()) view.focus()
      scrollTo(0, scroll)
      refreshOutline()
      requestAnimationFrame(() => {
        scrollTo(0, scroll)
        updatePosition()
      })
    } catch (error) {
      host.failed(String(error))
    } finally {
      applying = false
    }
  })
  window.mindmap = { snapshot }
  host.ready()
}
