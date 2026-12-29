const app = 'ee_cloud_transfers'
const sizeFormatter = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 })
const unlimitedQuota = -3 // OCP\Files\FileInfo::SPACE_UNLIMITED in the OCS response.
const states = {
	queued: 'Queued',
	uploading: 'Uploading',
	'waiting-network': 'Waiting to reconnect',
	paused: 'Paused',
	'awaiting-file': 'Needs original file',
	assembling: 'Finishing upload',
	done: 'Complete',
	verified: 'Verified contents',
	error: 'Needs attention',
	'needs-review': 'Confirm upload',
	verifying: 'Verifying upload',
	cancelling: 'Cancelling',
	'cancel-pending': 'Cancellation pending',
	cancelled: 'Cancelled',
}

function readableBytes(bytes) {
	const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB']
	let value = Number.isFinite(bytes) && bytes > 0 ? bytes : 0
	let unit = 0
	while (value >= 1024 && unit < units.length - 1) {
		value /= 1024
		unit++
	}
	return sizeFormatter.format(value) + ' ' + units[unit]
}

function readableTime(seconds) {
	const minutes = Math.ceil(seconds / 60)
	if (minutes > 60) {
		return Math.floor(minutes / 60) + ' h ' + minutes % 60 + ' min left'
	}
	return seconds < 60 ? Math.ceil(seconds) + ' s left' : minutes + ' min left'
}

function loadSession() {
	const input = document.getElementById('initial-state-' + app + '-session')
	const decoded = Uint8Array.from(atob(input?.value ?? ''), character => character.charCodeAt(0))
	const state = JSON.parse(new TextDecoder().decode(decoded))
	if (typeof state.userId !== 'string' || !state.userId || typeof state.baseUrl !== 'string') {
		throw new Error('This session needs a Cloudey sign-in.')
	}
	return state
}

function quotaSummary(quota) {
	const limit = quota?.quota
	if (limit === unlimitedQuota || limit === 'none') return 'No account quota'
	const used = quota?.used
	if (!Number.isSafeInteger(limit) || limit < 0 || !Number.isSafeInteger(used) || used < 0) {
		return 'Quota information unavailable'
	}
	const available = Math.max(0, limit - used)
	return readableBytes(available) + ' left in ' + readableBytes(limit) + ' quota'
}

function bindQuotaSummary(output, { baseUrl, userId }) {
	if (!output) return () => {}
	const endpoint = baseUrl.replace(/\/$/, '') + '/ocs/v2.php/cloud/user?format=json'
	output.textContent = 'Checking quota…'
	let active
	return async () => {
		active?.abort()
		const controller = new AbortController()
		active = controller
		const timeout = setTimeout(() => controller.abort(), 8000)
		let quota
		try {
			const response = await fetch(endpoint, {
				mode: 'same-origin',
				credentials: 'same-origin',
				redirect: 'error',
				cache: 'no-store',
				signal: controller.signal,
				headers: { Accept: 'application/json', 'OCS-APIRequest': 'true' },
			})
			if (response.ok) {
				const { ocs } = await response.json()
				if (ocs?.meta?.status === 'ok' && ocs.data?.id === userId) quota = ocs.data.quota
			}
		} catch {
			// The readout is independent of the upload queue.
		} finally {
			clearTimeout(timeout)
		}
		if (active === controller) {
			active = null
			const text = quotaSummary(quota)
			if (output.textContent !== text) output.textContent = text
		}
	}
}

function requestToken() {
	return window.OC?.requestToken || document.head.dataset.requesttoken || ''
}

async function readEntry(entry, directories, files) {
	if (entry.isFile) {
		const file = await new Promise((resolve, reject) => entry.file(resolve, reject))
		if (directories.length) {
			Object.defineProperty(file, 'webkitRelativePath', {
				value: [...directories, file.name].join('/'),
			})
		}
		files.push(file)
		return
	}
	if (!entry.isDirectory) {
		throw new Error('A dropped item could not be read. Try choosing it with the file picker.')
	}
	const reader = entry.createReader()
	const path = [...directories, entry.name]
	while (true) {
		const batch = await new Promise((resolve, reject) => reader.readEntries(resolve, reject))
		if (!batch.length) return
		for (const child of batch) {
			await readEntry(child, path, files)
		}
	}
}

async function droppedFiles(transfer) {
	// The drag data store becomes protected as soon as the drop callback returns.
	const items = Array.from(transfer.items ?? []).filter(item => item.kind === 'file')
	const selected = Array.from(transfer.files ?? [])
	const entries = items.map(item => ({
		entry: item.webkitGetAsEntry?.(),
		file: item.getAsFile(),
	}))
	const files = []
	for (const item of entries) {
		if (item.entry) {
			await readEntry(item.entry, [], files)
		} else if (item.file) {
			files.push(item.file)
		}
	}
	return entries.length ? files : selected
}

function rowView(template, row) {
	const card = template.content.firstElementChild.cloneNode(true)
	const parts = Object.fromEntries(Array.from(card.querySelectorAll('[data-part]'),
		element => [element.dataset.part, element]))
	const buttons = Object.fromEntries(Array.from(card.querySelectorAll('[data-action]'),
		button => [button.dataset.action, button]))
	card.dataset.transferId = row.id
	return { card, parts, buttons, previous: null, check: null }
}

function updateRow(view, row, check) {
	const fields = ['state', 'name', 'path', 'progress', 'uploaded', 'size', 'speed', 'eta', 'error', 'hasFile']
	if (view.previous && view.check === check && fields.every(field => view.previous[field] === row[field])) return
	view.previous = { ...row }
	view.check = check
	const { card, parts, buttons } = view
	const wasFocused = card.contains(document.activeElement) ? document.activeElement : null
	const state = row.state
	const name = row.name || 'File'
	const progress = parts.progress
	parts.name.textContent = name
	parts.path.textContent = row.path ?? ''
	parts.state.textContent = states[state] ?? 'Unknown status'
	card.dataset.state = state
	const isCancelling = ['cancelling', 'cancel-pending', 'cancelled'].includes(state)
	progress.hidden = isCancelling || state === 'needs-review'
	parts.details.hidden = progress.hidden
	progress.value = Math.max(0, Math.min(1, row.progress || 0))
	progress.setAttribute('aria-label', (state === 'verifying' ? 'Verification' : 'Upload') + ' progress for ' + name)
	const details = [(state === 'verifying' ? 'Checked ' : '') + readableBytes(row.uploaded) + ' of ' + readableBytes(row.size)]
	if (state === 'uploading' && row.speed > 0) {
		details.push(readableBytes(row.speed) + '/s')
	}
	if (state === 'uploading' && Number.isFinite(row.eta) && row.eta > 0) {
		details.push(readableTime(row.eta))
	}
	parts.details.textContent = details.join(' · ')
	const error = typeof row.error === 'string' ? row.error : ''
	parts.error.textContent = error
	parts.error.hidden = !error

	const canRetry = ['paused', 'error'].includes(state)
	const canAttach = state === 'awaiting-file' || (canRetry && !row.hasFile)
	buttons.attach.hidden = !canAttach
	buttons.duplicate.hidden = state !== 'queued' || !row.hasFile
	buttons.duplicate.textContent = check?.controller ? 'Stop duplicate check' : 'Check duplicates'
	parts['duplicate-result'].hidden = buttons.duplicate.hidden || !check?.text
	parts['duplicate-text'].textContent = check?.text || ''
	parts['duplicate-link'].textContent = check?.path || ''
	parts['duplicate-link'].hidden = !check?.url
	if (check?.url) parts['duplicate-link'].href = check.url
	else parts['duplicate-link'].removeAttribute('href')
	buttons.pause.hidden = !['queued', 'uploading', 'verifying', 'waiting-network'].includes(state)
	buttons.pause.textContent = state === 'verifying' ? 'Stop verification' : 'Pause'
	buttons.retry.hidden = !(['needs-review', 'waiting-network'].includes(state) || (canRetry && row.hasFile))
	buttons.retry.textContent = state === 'needs-review' ? 'Verify upload' : state === 'paused' ? 'Resume'
		: state === 'waiting-network' ? 'Retry now' : 'Retry'
	buttons.cancel.hidden = !['queued', 'uploading', 'paused', 'waiting-network', 'awaiting-file', 'error', 'cancel-pending'].includes(state)
	buttons.cancel.textContent = state === 'cancel-pending' ? 'Finish cancellation' : 'Cancel'
	parts.actions.hidden = Object.values(buttons).every(button => button.hidden)
	for (const button of Object.values(buttons)) {
		button.setAttribute('aria-label', button.textContent + ' for ' + name)
	}
	if (wasFocused?.hidden) {
		const fallback = Object.values(buttons).find(button => !button.hidden) ?? card
		fallback.focus({ preventScroll: true })
	}
}

function queueText(rows) {
	let pending = 0
	let reconnecting = 0
	let active = 0
	let complete = 0
	let attention = 0
	let cancelled = 0
	for (const row of rows) {
		if (['queued', 'paused', 'awaiting-file'].includes(row.state)) pending++
		else if (row.state === 'waiting-network') reconnecting++
		else if (['uploading', 'assembling', 'verifying', 'cancelling'].includes(row.state)) active++
		else if (['done', 'verified'].includes(row.state)) complete++
		else if (row.state === 'cancelled') cancelled++
		else attention++
	}
	const counts = [
		[pending, 'waiting'],
		[reconnecting, 'waiting to reconnect'],
		[active, 'in progress'],
		[complete, 'complete'],
		[attention, attention === 1 ? 'needs attention' : 'need attention'],
		[cancelled, 'cancelled'],
	]
	return counts.filter(([count]) => count).map(([count, label]) => count + ' ' + label).join(' · ')
		|| 'Choose files to create your queue.'
}

function bindFolderPicker(element, directory, listFolders) {
	const dialog = element('folder-picker')
	if (typeof dialog?.showModal !== 'function') return () => null
	const browse = element('browse')
	const title = element('folder-title')
	const breadcrumbs = element('folder-path')
	const folders = element('folder-list')
	const status = element('folder-status')
	const retry = element('folder-retry')
	const useFolder = element('folder-use')
	let request
	let path = []
	let selected = null

	function folderButton(label, parts) {
		const button = document.createElement('button')
		button.type = 'button'
		button.textContent = label
		button.dir = 'auto'
		button.addEventListener('click', () => void load(parts))
		return button
	}

	async function load(parts) {
		request?.abort()
		const controller = request = new AbortController()
		path = parts
		title.focus({ preventScroll: true })
		breadcrumbs.replaceChildren()
		folders.replaceChildren()
		for (const [index, name] of ['My files', ...parts].entries()) {
			const crumb = document.createElement('li')
			if (index === parts.length) {
				const current = document.createElement('span')
				current.setAttribute('aria-current', 'location')
				current.dir = 'auto'
				current.title = name
				current.textContent = name
				crumb.append(current)
			} else {
				const button = folderButton(name, parts.slice(0, index))
				button.title = name
				crumb.append(button)
			}
			breadcrumbs.append(crumb)
		}
		status.textContent = 'Loading folders…'
		useFolder.disabled = true
		retry.hidden = true
		try {
			const { writable, names } = await listFolders(parts, controller.signal)
			if (controller.signal.aborted || !dialog.open) return
			const children = document.createDocumentFragment()
			for (const name of names) {
				const item = document.createElement('li')
				item.append(folderButton(name, [...parts, name]))
				children.append(item)
			}
			folders.replaceChildren(children)
			status.textContent = !writable ? 'You cannot upload to this folder.'
				: names.length ? '' : 'No subfolders.'
			useFolder.disabled = !writable
		} catch (error) {
			if (controller.signal.aborted || !dialog.open) return
			status.textContent = error.message || 'The folder listing could not load.'
			retry.hidden = false
		}
	}

	browse.hidden = false
	browse.addEventListener('click', () => {
		dialog.showModal()
		void load(selected ?? [])
	})
	function closePicker() {
		request?.abort()
		dialog.close()
	}
	directory.addEventListener('input', () => { selected = null })
	retry.addEventListener('click', () => void load(path))
	element('folder-close').addEventListener('click', closePicker)
	dialog.addEventListener('keydown', event => {
		if (event.key !== 'Escape') return
		event.preventDefault()
		event.stopPropagation()
		closePicker()
	})
	useFolder.addEventListener('click', () => {
		selected = path
		directory.value = path.join('/')
		closePicker()
	})
	dialog.addEventListener('close', () => {
		if (dialog.open) return
		request?.abort()
		browse.focus({ preventScroll: true })
	})
	return () => selected
}

async function mount(root) {
	const element = name => root.querySelector('#ee-transfer-' + name)
	const drop = element('drop')
	const directory = element('directory')
	const filesInput = element('files-input')
	const foldersInput = element('folders-input')
	const resumeInput = element('resume-input')
	const resumeFolderInput = element('resume-folder-input')
	const attachFolder = element('attach-folder')
	const folderResumeStatus = element('folder-resume-status')
	const selectFiles = element('select-files')
	const selectFolders = element('select-folders')
	const summary = element('summary')
	const notice = element('error')
	const start = element('start')
	const list = element('items')
	const template = element('item-template')
	const heading = element('queue-title')
	const views = new Map()
	const checks = new Map()
	let rows = []
	let ready = false
	let attaching = null
	let dragDepth = 0
	let refreshQuota = () => {}

	function showError(message) {
		notice.textContent = message
		notice.hidden = !message
	}

	function render(nextRows) {
		rows = nextRows
		let uploadCompleted = false
		let folderWaiting = 0
		const current = new Set(rows.map(row => row.id))
		for (const [id, view] of views) {
			if (current.has(id)) continue
			if (view.card.contains(document.activeElement)) heading.focus()
			view.card.remove()
			views.delete(id)
		}
		for (const row of rows) {
			if (row.awaitsOriginalFolder) folderWaiting++
			if (row.state !== 'queued') {
				checks.get(row.id)?.controller?.abort()
				checks.delete(row.id)
			}
			let view = views.get(row.id)
			if (!view) {
				view = rowView(template, row)
				views.set(row.id, view)
				list.append(view.card)
			}
			if (view.previous && !['done', 'verified'].includes(view.previous.state)
				&& ['done', 'verified'].includes(row.state)) uploadCompleted = true
			updateRow(view, row, checks.get(row.id))
		}
		if (uploadCompleted) void refreshQuota()
		const description = queueText(rows)
		if (summary.textContent !== description) summary.textContent = description
		element('empty').hidden = !ready || rows.length > 0
		const disabled = !ready || !rows.some(row => row.state === 'queued' && row.hasFile)
		if (disabled && document.activeElement === start) heading.focus()
		start.disabled = disabled
		const focusFolder = document.activeElement === attachFolder
		attachFolder.hidden = !ready || !('webkitdirectory' in resumeFolderInput)
			|| folderWaiting < 2
		if (attachFolder.hidden && focusFolder) (disabled ? heading : start).focus()
	}

	try {
		const session = loadSession()
		refreshQuota = bindQuotaSummary(element('storage-status'), session)
		void refreshQuota()
		if (!requestToken()) throw new Error('Refresh this page to renew your sign-in.')
		const entry = new URL(import.meta.url)
		const queueModule = new URL('./queue.js', entry)
		queueModule.search = entry.search
		const { createUploadQueue } = await import(queueModule.href)
		const queue = createUploadQueue({ ...session, requestToken, onChange: render })
		await queue.restore()
		const selectedFolder = bindFolderPicker(element, directory, queue.listFolders)
		ready = true
		directory.disabled = false
		selectFiles.disabled = false
		selectFolders.hidden = !('webkitdirectory' in foldersInput)
		selectFolders.disabled = false
		render(rows)

		function destination() {
			return selectedFolder() ?? directory.value.trim().replace(/^\/+|\/+$/g, '')
		}

		async function perform(operation) {
			showError('')
			try {
				await operation()
			} catch (error) {
				showError(error instanceof Error && error.message ? error.message : 'The upload queue could not complete that action.')
			}
		}

		function addSelected(files, path) {
			if (!files.length) throw new Error('Choose files or a folder that contains files.')
			queue.addFiles(files, { directory: path })
		}

		async function inspectDuplicates(id) {
			const running = checks.get(id)?.controller
			if (running) {
				running.abort()
				checks.delete(id)
				render(rows)
				return
			}
			for (const [otherId, check] of checks) {
				if (check.controller) {
					check.controller.abort()
					checks.delete(otherId)
				}
			}
			const controller = new AbortController()
			checks.set(id, { controller, text: 'Checking files…' })
			render(rows)
			let lastProgress = 0
			try {
				const { candidate, changed } = await queue.checkDuplicates(id, controller.signal, (checked, total) => {
					const now = performance.now()
					if (controller.signal.aborted || now - lastProgress < 1000) return
					lastProgress = now
					checks.set(id, { controller, text: `Comparing a file · ${readableBytes(checked)} of ${readableBytes(total)}` })
					render(rows)
				})
				if (controller.signal.aborted) return
				if (candidate) {
					checks.set(id, { text: 'Identical file found.', path: candidate.path,
						url: session.baseUrl.replace(/\/$/, '') + '/f/' + candidate.id })
				} else {
					checks.set(id, { text: changed ? 'Some files were unavailable. Check again to include them.'
						: 'No identical file found in My files.' })
				}
			} catch (error) {
				if (!controller.signal.aborted) checks.set(id, { text: error.message || 'The duplicate check could not finish.' })
			}
			render(rows)
		}

		selectFiles.addEventListener('click', () => filesInput.click())
		selectFolders.addEventListener('click', () => foldersInput.click())
		for (const input of [filesInput, foldersInput]) {
			input.addEventListener('change', () => {
				const files = Array.from(input.files)
				input.value = ''
				if (files.length) perform(() => addSelected(files, destination()))
			})
		}

		const carriesFiles = event => Array.from(event.dataTransfer?.types ?? []).includes('Files')
		drop.addEventListener('dragenter', event => {
			if (!carriesFiles(event)) return
			event.preventDefault()
			dragDepth++
			drop.classList.add('ee-transfer-drop-active')
		})
		drop.addEventListener('dragover', event => {
			if (!carriesFiles(event)) return
			event.preventDefault()
			event.dataTransfer.dropEffect = 'copy'
		})
		drop.addEventListener('dragleave', () => {
			dragDepth = Math.max(0, dragDepth - 1)
			if (!dragDepth) drop.classList.remove('ee-transfer-drop-active')
		})
		drop.addEventListener('drop', event => {
			if (!carriesFiles(event)) return
			event.preventDefault()
			dragDepth = 0
			drop.classList.remove('ee-transfer-drop-active')
			const path = destination()
			perform(async () => addSelected(await droppedFiles(event.dataTransfer), path))
		})

		resumeInput.addEventListener('change', () => {
			const file = resumeInput.files[0]
			const id = attaching
			resumeInput.value = ''
			attaching = null
			if (file && id) perform(() => {
				if (queue.attachFile(id, file) === false) {
					throw new Error('Choose the original file with the same name, size and modification time.')
				}
			})
		})
		resumeInput.addEventListener('cancel', () => { attaching = null })
		attachFolder.addEventListener('click', () => {
			folderResumeStatus.textContent = ''
			resumeFolderInput.click()
		})
		resumeFolderInput.addEventListener('change', () => {
			const files = Array.from(resumeFolderInput.files)
			resumeFolderInput.value = ''
			if (!files.length) return
			void perform(() => {
				const { attached, ambiguous } = queue.attachFolder(files)
				const messages = []
				if (attached) messages.push(attached === 1 ? '1 original attached.' : attached + ' originals attached.')
				if (ambiguous) messages.push('Choose originals individually where more than one match was found.')
				folderResumeStatus.textContent = messages.join(' ') || 'No waiting uploads matched this folder.'
			})
		})
		start.addEventListener('click', () => perform(() => queue.start()))
		list.addEventListener('click', event => {
			const button = event.target instanceof Element ? event.target.closest('button[data-action]') : null
			const card = button?.closest('[data-transfer-id]')
			const row = card && rows.find(item => item.id === card.dataset.transferId)
			if (!row || button.hidden || button.disabled) return
			const { id } = row
			switch (button.dataset.action) {
				case 'attach':
					attaching = id
					resumeInput.click()
					break
				case 'pause':
					perform(() => queue.pause(id))
					break
				case 'duplicate':
					void inspectDuplicates(id)
					break
				case 'retry':
					perform(() => queue.retry(id))
					break
				case 'cancel':
					perform(() => queue.cancel(id))
					break
			}
		})
	} catch {
		showError('The upload queue could not start. Reload this page or open Files to upload.')
		summary.textContent = 'Queue unavailable'
	}
}

const root = document.getElementById('ee-transfers')
if (root) void mount(root)
