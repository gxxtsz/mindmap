import { defaultHighlightStyle, HighlightStyle, syntaxHighlighting } from '@codemirror/language'
import { oneDark } from '@codemirror/theme-one-dark'
import { tags } from '@lezer/highlight'
import { Crepe } from '@milkdown/crepe'
import { setCodeMirrorTheme } from '@milkdown/crepe/feature/code-mirror'
import { editorViewCtx } from '@milkdown/kit/core'
import { uploadConfig } from '@milkdown/kit/plugin/upload'
import { Selection } from '@milkdown/kit/prose/state'
import { installCodeBlock } from './code.js'
import { installCursorScrolling, restoreTextRange, selectHeading, textRange, visibleTextRange } from './cursor.js'
import { configureHistory, installHistory } from './history.js'
import { imageUploadWidget, installImageClipboard } from './images.js'
import { locale } from './locale.js'
import { installTableLayout } from './table.js'
import { installToolbarOverflow } from './toolbar.js'

const assetPrefix = 'mindmap-asset:'
// 与 markdown/editor.py 的 _EDITOR_PROTOCOL 一致。版本 1 支持首帧通知、
// 按版本取稿和选区恢复。仅在下方全部信号已连接后声明就绪。
const editorProtocol = 1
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
      const encoded = await new Promise(resolve => {
        const reader = new FileReader()
        reader.onload = () => resolve(reader.result.split(',')[1])
        // 无法读取的文件和空图片都交给宿主校验，确保用户能收到错误提示。
        reader.onerror = () => resolve('')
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

  crepe.editor.config(configureHistory)
  // 截图工具有时会同时提供 HTML 和原始图片，优先走资源上传以保留图片字节。
  crepe.editor.config(ctx => ctx.update(uploadConfig.key, config => ({
    ...config, enableHtmlFileUploader: true, uploadWidgetFactory: imageUploadWidget,
    // 上传插件只在正常返回时清理占位。宿主已提示失败，返回空列表保留原文。
    uploader: (...args) => config.uploader(...args).catch(() => []),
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
  installCursorScrolling(view, toolbarHeight)
  const reportHistory = installHistory(view, host, () => epoch, () => composing || uploading)
  crepe.on(listener => listener.stateUpdated((_, state) => {
    if (!applying) reportHistory(state)
  }))
  const closeMenu = installToolbarOverflow(view)
  installCodeBlock(crepe, view)
  installTableLayout(crepe, view, toolbarHeight)
  installImageClipboard(crepe, view, host, imagePattern, active => {
    uploading += active ? 1 : -1
    host.busy(composing, uploading > 0)
    if (!active) scheduleCommit()
  })

  // 只移动光标也要更新标签现场，但不生成撤销记录或序列化正文。
  // 有内容改动时随同一份草稿提交通道上报，确保选区与正文版本匹配。
  crepe.on(listener => listener.stateUpdated((_, state, previous) => {
    if (!epoch || applying || state.doc !== previous.doc || state.selection.eq(previous.selection)) return
    host.selection(epoch, sequence, ...textRange(state.selection))
  }))

  function snapshot(knownEpoch, knownSequence) {
    if (composing || view.composing || uploading) return JSON.stringify({ busy: true })
    const state = {
      epoch, sequence, scroll: Math.round(scrollY), selection: visibleTextRange(view, toolbarHeight()),
    }
    // 宿主可能尚未收到最后一次 dirty。由编辑器核对版本，只有已提交的正文才可省略。
    // 同步取稿已接手本轮提交。取消尚未到期的停笔提交，若写入失败，宿主
    // 仍保留旧序号，下次读取会再次带回全文。手动查询和定时提交均不传版本。
    if (knownEpoch === epoch) {
      clearTimeout(timer)
      if (knownSequence === sequence) return JSON.stringify(state)
    }
    const images = new Set()
    view.state.doc.descendants(node => {
      if (node.type.name === 'image' || node.type.name === 'image-block') {
        const match = imagePattern.exec(node.attrs.src)
        if (match) images.add(match[1])
      }
    })
    return JSON.stringify({ ...state, source: crepe.getMarkdown(), images: Array.from(images) })
  }

  function scheduleCommit() {
    clearTimeout(timer)
    if (!editable || uploading || composing) return
    timer = setTimeout(() => {
      if (view.composing) return scheduleCommit()
      if (editable && sequence) host.commit(snapshot())
    }, 180)
  }

  // Qt 的同步取稿请求可能先于刚发出的键盘事件到达渲染进程。让出当前任务，
  // 先处理排队的输入，再在同一次请求中读取版本和正文。后台标签也不依赖动画帧。
  host.requestSnapshot.connect((request, knownEpoch, knownSequence) => {
    scheduler.postTask(() => snapshot(knownEpoch, knownSequence))
      .then(payload => host.snapshotReady(request, payload), error => {
        console.error(error)
        host.snapshotReady(request, '')
      })
  })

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
    if (document.body.classList.contains('standby')) return document.querySelector('#standby').offsetHeight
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
    if (frame) {
      cancelAnimationFrame(frame)
      refreshOutline()
    }
    if (index < 0 || index >= headings.length) return
    closeMenu()
    target = index
    selectHeading(view, headings[index])
    if (editable) {
      view.focus()
      host.headingSelected(epoch)
    }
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
    // Crepe 把虚拟光标放在首段之前。浏览器的 Ctrl+Home 可能选中这个
    // 不可编辑的元素，随后退回旧光标。仅接管正文，保留代码编辑器的键位。
    if (editable && event.target === view.dom && event.key === 'Home' && event.ctrlKey &&
        !event.shiftKey && !event.altKey && !event.isComposing) {
      const start = Selection.findFrom(view.state.doc.resolve(0), 1, true)
      if (start) {
        event.preventDefault()
        event.stopPropagation()
        view.dispatch(view.state.tr.setSelection(start))
        scrollTo(0, 0)
      }
      return
    }
    if (event.ctrlKey && !event.shiftKey && event.key.toLowerCase() === 's') {
      event.preventDefault()
      if (!event.repeat) host.requestSave()
    }
  }, true)

  // 首次点击可能先于 Qt 完成旧分屏的草稿提交。记下点击时的正文坐标，
  // 只在本页获得编辑权后定位，失焦或切换失败时不能沿用这次点击。
  let clickPosition
  view.dom.addEventListener('pointerdown', event => {
    if (event.button !== 0 || !document.body.classList.contains('standby')) return
    clickPosition = { left: event.clientX, top: event.clientY }
  }, true)
  window.addEventListener('blur', () => { clickPosition = null })
  // 从标签名切回来时 Qt 的输入目标已是网页，正文可能还停在只读时的失焦状态。
  // Qt 激活和 WebChannel 消息允许任一种先后顺序，不抢占页内其他输入框。
  function focusDocument() {
    if (epoch && editable && document.hasFocus() && document.activeElement === document.body) {
      const top = toolbarHeight()
      const [anchor, head] = visibleTextRange(view, top)
      restoreTextRange(view, anchor, head, top)
      view.focus()
    }
  }
  window.addEventListener('focus', focusDocument)
  function editMode(value, standby) {
    closeMenu()
    editable = value
    document.body.classList.toggle('readonly', !value)
    document.body.classList.toggle('standby', standby)
    crepe.setReadonly(!value)
    if (value && clickPosition && document.hasFocus()) {
      const hit = view.posAtCoords(clickPosition)
      if (hit) {
        view.dispatch(view.state.tr.setSelection(Selection.near(view.state.doc.resolve(hit.pos))))
        view.focus()
      }
    } else if (value) focusDocument()
    if (!standby) clickPosition = null
  }
  // 切换主题只重配已挂载的代码块，无需重新加载文档或清空编辑历史。
  function theme(dark) {
    document.body.classList.toggle('dark', dark)
    crepe.editor.action(setCodeMirrorTheme(dark ? oneDark : lightCode))
  }
  host.editMode.connect(editMode)
  host.theme.connect(theme)
  // WebEngine 排版结束时 Qt 仍可能只收到空白帧。等浏览器报告首次内容绘制后
  // 再撤掉宿主提示。空白只读页等没有可绘制文字的场景也要能结束加载。
  const painted = new PerformanceObserver(entries => {
    if (entries.getEntriesByName('first-contentful-paint').length) finishLoading()
  })
  painted.observe({ type: 'paint', buffered: true })
  let fallback
  let rendered = false
  function finishLoading() {
    if (!epoch || rendered) return
    rendered = true
    painted.disconnect()
    clearTimeout(fallback)
    host.rendered(epoch)
  }
  host.documentText.connect((version, source, scroll, dark, anchor, head) => {
    applying = true
    try {
      clearTimeout(timer)
      epoch = version
      sequence = 0
      lastPosition = lastOutline = ''
      target = -1
      theme(dark)
      closeMenu()
      crepe.setMarkdown(source, { addToHistory: false, origin: 'host' })
      if (version === 1) document.querySelector('#editor').classList.remove('loading')
      reportHistory(view.state)
      scrollTo(0, scroll)
      // 后续同步由 Crepe 根据实际修改映射原选区，不能重放旧文档坐标。
      let restored = false
      if (version === 1) {
        restored = restoreTextRange(view, anchor, head, toolbarHeight())
        if (editable && document.hasFocus()) view.focus()
      }
      host.selection(epoch, sequence, ...textRange(view.state.selection))
      refreshOutline()
      // 首帧通知与宿主下发新版本可能交错，旧通知会被丢弃，须确认新版本。
      if (rendered) host.rendered(version)
      else if (version === 1) fallback = setTimeout(finishLoading, 1000)
      const initial = view.state.selection
      requestAnimationFrame(() => {
        if (epoch !== version || sequence || target >= 0 || !initial.eq(view.state.selection)) return
        scrollTo(0, scroll)
        // 窗口变窄或变高时同一段内容可能换行，原滚动量不再对应原光标。
        // 只在离开时光标可见且选区仍有效时修正，纯阅读时保留原滚动位置。
        if (restored) view.dispatch(view.state.tr.scrollIntoView())
        updatePosition()
      })
    } catch (error) {
      host.failed(String(error))
    } finally {
      applying = false
    }
  })
  window.mindmap = { snapshot }
  host.ready(editorProtocol)
}
