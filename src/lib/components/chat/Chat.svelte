<script lang="ts">
	import { v4 as uuidv4 } from 'uuid';
	import { toast } from 'svelte-sonner';
	import mermaid from 'mermaid';
	import { PaneGroup, Pane, PaneResizer } from 'paneforge';

	import { getContext, onDestroy, onMount, tick } from 'svelte';
	const i18n: Writable<i18nType> = getContext('i18n');

	import { goto } from '$app/navigation';
	import { page } from '$app/stores';

	import { get, type Unsubscriber, type Writable } from 'svelte/store';
	import type { i18n as i18nType } from 'i18next';
	import { WEBUI_BASE_URL } from '$lib/constants';
	import { nativePaneShellContract } from '$lib/actions/nativePaneShellContract';
	import {
		bindChatEventChannel,
		chatResultMatchesCurrent,
		confirmConnectedSocketUser,
		createTemporaryChatId,
		hasStoppedResponseStatus,
		isEphemeralChatId,
		isPendingAssistantReply,
		isTemporaryChatId,
		mergeTaskIds,
		normalizeTaskIds,
		reconcileLoadedChatTaskState,
		requestSavedChatStop,
		selectChatEventChannel,
		shouldRequestInitialChatTasks,
		waitForConnectedSocket
	} from '$lib/utils/chat-session';
	import { clearChatDraft, readChatDraft, saveChatDraft } from '$lib/utils/chat-draft';

	import {
		activeResponseChatId,
		chatId,
		chats,
		config,
		type Model,
		models,
		tags as allTags,
		settings,
		showSidebar,
		WEBUI_NAME,
		banners,
		user,
		socket,
		showControls,
		showCallOverlay,
		currentChatPage,
		temporaryChatEnabled,
		mobile,
		showOverview,
		chatTitle,
		showArtifacts,
		tools,
		toolServers
	} from '$lib/stores';
	import {
		convertMessagesToHistory,
		copyToClipboard,
		getMessageContentParts,
		createMessagesList,
		extractSentencesForAudio,
		promptTemplate,
		splitStream,
		sleep,
		removeDetails,
		getPromptVariables,
		processDetails
	} from '$lib/utils';

	import { generateChatCompletion } from '$lib/apis/ollama';
	import {
		addTagById,
		createNewChat,
		deleteTagById,
		deleteTagsById,
		getAllTags,
		getChatById,
		getChatList,
		getTagsById,
		updateChatById
	} from '$lib/apis/chats';
	import { generateOpenAIChatCompletion } from '$lib/apis/openai';
	import { processWeb, processWebSearch, processYoutubeVideo } from '$lib/apis/retrieval';
	import { createOpenAITextStream } from '$lib/apis/streaming';
	import { queryMemory } from '$lib/apis/memories';
	import { getAndUpdateUserLocation, getUserSettings } from '$lib/apis/users';
	import {
		chatCompleted,
		generateQueries,
		chatAction,
		generateMoACompletion,
		resumeTemporaryChat,
		stopTask,
		stopTasksByChatId,
		getTaskIdsByChatId
	} from '$lib/apis';
	import { getTools } from '$lib/apis/tools';

	import Banner from '../common/Banner.svelte';
	import MessageInput from '$lib/components/chat/MessageInput.svelte';
	import Messages from '$lib/components/chat/Messages.svelte';
	import Navbar from '$lib/components/chat/Navbar.svelte';
	import ChatControls from './ChatControls.svelte';
	import CurrentSelectionToolbar from './CurrentSelectionToolbar.svelte';
	import EventConfirmDialog from '../common/ConfirmDialog.svelte';
	import Placeholder from './Placeholder.svelte';
	import NotificationToast from '../NotificationToast.svelte';
	import Spinner from '../common/Spinner.svelte';

	export let chatIdProp = '';

	let loading = false;

	const eventTarget = new EventTarget();
	let controlPane;
	let controlPaneComponent;

	let autoScroll = true;
	let processing = '';
	let messagesContainerElement: HTMLDivElement;

	let navbarElement;

	let showEventConfirmation = false;
	let eventConfirmationTitle = '';
	let eventConfirmationMessage = '';
	let eventConfirmationInput = false;
	let eventConfirmationInputPlaceholder = '';
	let eventConfirmationInputValue = '';
	let eventCallback = null;

	let chatIdUnsubscriber: Unsubscriber | undefined;
	let chatEventBinding: ReturnType<typeof bindChatEventChannel> | undefined;
	let chatEventBindingUnsubscribers: Unsubscriber[] = [];
	let reconnectSocket: any = null;
	let reconnectHandler: (() => Promise<void>) | null = null;
	let reconnectReconciliationEpoch = 0;
	let selectionToolbarDesktop = false;
	let selectionToolbarMediaQuery: MediaQueryList | null = null;
	let selectionToolbarMediaQueryHandler: (() => void) | null = null;
	let nativeSelectionToolbarMounted = false;

	let selectedModels = [''];
	let atSelectedModel: Model | undefined;
	let selectedModelIds = [];
	$: nativeCompatibility = $config?.compatibility_profile === 'native';
	$: selectedModelIds = atSelectedModel !== undefined ? [atSelectedModel.id] : selectedModels;
	const focusComposerForCurrentState = () => {
		// The current reference leaves a reopened saved conversation neutral so
		// sidebar/folder navigation keeps keyboard focus. New chats and the
		// v0.11.3 compatibility profile retain their established autofocus.
		if (!nativeCompatibility || !get(chatId)) document.getElementById('chat-input')?.focus();
	};

	let selectedToolIds = [];
	let imageGenerationEnabled = false;
	let webSearchEnabled = false;
	let codeInterpreterEnabled = false;

	let chat = null;
	let tags = [];

	let history = {
		messages: {},
		currentId: null
	};
	$: nativeSelectionToolbarMounted = Boolean(
		nativeCompatibility &&
			history.currentId &&
			(selectionToolbarDesktop ||
				(history.messages[history.currentId]?.done === true &&
					!hasStoppedResponseStatus(history.messages[history.currentId])))
	);

	let taskIds = null;
	$: activeResponseChatId.set(taskIds?.length ? $chatId : '');

	// Chat Input
	let prompt = '';
	let chatFiles = [];
	let files = [];
	let params = {};
	let draftReady = false;

	const draftContext = (id = '') => ({
		userId: $user?.id,
		chatId: id ?? '',
		temporary: $temporaryChatEnabled
	});

	const restoreDraft = (id = '') => {
		const input = readChatDraft(localStorage, draftContext(id));
		if (!input) return;

		prompt = input.prompt;
		files = input.files;
		selectedToolIds = input.selectedToolIds;
		webSearchEnabled = input.webSearchEnabled;
		imageGenerationEnabled = input.imageGenerationEnabled;
		codeInterpreterEnabled = input.codeInterpreterEnabled;
	};

	$: if (chatIdProp) {
		(async () => {
			draftReady = false;
			loading = true;
			console.log(chatIdProp);

			prompt = '';
			files = [];
			selectedToolIds = [];
			webSearchEnabled = false;
			imageGenerationEnabled = false;

			if (chatIdProp && (await loadChat())) {
				await tick();
				loading = false;

				restoreDraft(chatIdProp);
				draftReady = true;

				window.setTimeout(() => scrollToBottom(), 0);
				focusComposerForCurrentState();
			} else {
				await goto('/');
			}
		})();
	}

	$: if (selectedModels && chatIdProp !== '') {
		saveSessionSelectedModels();
	}

	const saveSessionSelectedModels = () => {
		if (selectedModels.length === 0 || (selectedModels.length === 1 && selectedModels[0] === '')) {
			return;
		}
		sessionStorage.selectedModels = JSON.stringify(selectedModels);
		console.log('saveSessionSelectedModels', selectedModels, sessionStorage.selectedModels);
	};

	$: if (selectedModels) {
		setToolIds();
	}

	$: if (atSelectedModel || selectedModels) {
		setToolIds();
	}

	const setToolIds = async () => {
		if (!$tools) {
			tools.set(await getTools(localStorage.token));
		}

		if (selectedModels.length !== 1 && !atSelectedModel) {
			return;
		}

		const model = atSelectedModel ?? $models.find((m) => m.id === selectedModels[0]);
		if (model) {
			selectedToolIds = (model?.info?.meta?.toolIds ?? []).filter((id) =>
				$tools.find((t) => t.id === id)
			);
		}
	};

	const showMessage = async (message) => {
		const _chatId = JSON.parse(JSON.stringify($chatId));
		let _messageId = JSON.parse(JSON.stringify(message.id));

		let messageChildrenIds = [];
		if (_messageId === null) {
			messageChildrenIds = Object.keys(history.messages).filter(
				(id) => history.messages[id].parentId === null
			);
		} else {
			messageChildrenIds = history.messages[_messageId].childrenIds;
		}

		while (messageChildrenIds.length !== 0) {
			_messageId = messageChildrenIds.at(-1);
			messageChildrenIds = history.messages[_messageId].childrenIds;
		}

		history.currentId = _messageId;

		await tick();
		await tick();
		await tick();

		const messageElement = document.getElementById(`message-${message.id}`);
		if (messageElement) {
			messageElement.scrollIntoView({ behavior: 'smooth' });
		}

		await tick();
		saveChatHandler(_chatId, history);
	};

	const chatEventHandler = async (event, cb) => {
		console.log(event);

		if (event.chat_id === $chatId) {
			await tick();
			let message = history.messages[event.message_id];

			if (message) {
				const type = event?.data?.type ?? null;
				const data = event?.data?.data ?? null;

				if (type === 'status') {
					if (message?.statusHistory) {
						message.statusHistory.push(data);
					} else {
						message.statusHistory = [data];
					}
				} else if (type === 'chat:completion') {
					chatCompletionEventHandler(data, message, event.chat_id);
				} else if (type === 'chat:message:delta' || type === 'message') {
					message.content += data.content;
				} else if (type === 'chat:message' || type === 'replace') {
					message.content = data.content;
				} else if (type === 'chat:message:files' || type === 'files') {
					message.files = data.files;
				} else if (type === 'chat:title') {
					chatTitle.set(data);
					currentChatPage.set(1);
					await chats.set(await getChatList(localStorage.token, $currentChatPage));
				} else if (type === 'chat:tags') {
					chat = await getChatById(localStorage.token, $chatId);
					allTags.set(await getAllTags(localStorage.token));
				} else if (type === 'source' || type === 'citation') {
					if (data?.type === 'code_execution') {
						// Code execution; update existing code execution by ID, or add new one.
						if (!message?.code_executions) {
							message.code_executions = [];
						}

						const existingCodeExecutionIndex = message.code_executions.findIndex(
							(execution) => execution.id === data.id
						);

						if (existingCodeExecutionIndex !== -1) {
							message.code_executions[existingCodeExecutionIndex] = data;
						} else {
							message.code_executions.push(data);
						}

						message.code_executions = message.code_executions;
					} else {
						// Regular source.
						if (message?.sources) {
							message.sources.push(data);
						} else {
							message.sources = [data];
						}
					}
				} else if (type === 'notification') {
					const toastType = data?.type ?? 'info';
					const toastContent = data?.content ?? '';

					if (toastType === 'success') {
						toast.success(toastContent);
					} else if (toastType === 'error') {
						toast.error(toastContent);
					} else if (toastType === 'warning') {
						toast.warning(toastContent);
					} else {
						toast.info(toastContent);
					}
				} else if (type === 'confirmation') {
					eventCallback = cb;

					eventConfirmationInput = false;
					showEventConfirmation = true;

					eventConfirmationTitle = data.title;
					eventConfirmationMessage = data.message;
				} else if (type === 'execute') {
					eventCallback = cb;

					try {
						// Use Function constructor to evaluate code in a safer way
						const asyncFunction = new Function(`return (async () => { ${data.code} })()`);
						const result = await asyncFunction(); // Await the result of the async function

						if (cb) {
							cb(result);
						}
					} catch (error) {
						console.error('Error executing code:', error);
					}
				} else if (type === 'input') {
					eventCallback = cb;

					eventConfirmationInput = true;
					showEventConfirmation = true;

					eventConfirmationTitle = data.title;
					eventConfirmationMessage = data.message;
					eventConfirmationInputPlaceholder = data.placeholder;
					eventConfirmationInputValue = data?.value ?? '';
				} else {
					console.log('Unknown message type', data);
				}

				history.messages[event.message_id] = message;
			}
		}
	};

	const onMessageHandler = async (event: {
		origin: string;
		data: { type: string; text: string };
	}) => {
		if (event.origin !== window.origin) {
			return;
		}

		// Replace with your iframe's origin
		if (event.data.type === 'input:prompt') {
			console.debug(event.data.text);

			const inputElement = document.getElementById('chat-input');

			if (inputElement) {
				prompt = event.data.text;
				inputElement.focus();
			}
		}

		if (event.data.type === 'action:submit') {
			console.debug(event.data.text);

			if (prompt !== '') {
				await tick();
				submitPrompt(prompt);
			}
		}

		if (event.data.type === 'input:prompt:submit') {
			console.debug(event.data.text);

			if (event.data.text !== '') {
				await tick();
				submitPrompt(event.data.text);
			}
		}
	};

	const updateChatEventSubscription = () => {
		const currentSocket = get(socket);
		const currentConfig = get(config);
		const channel = selectChatEventChannel(currentConfig);
		if (
			chatEventBinding?.socket === currentSocket &&
			chatEventBinding?.channel === channel
		) {
			return;
		}

		chatEventBinding?.cleanup();
		chatEventBinding = bindChatEventChannel(currentSocket, chatEventHandler, currentConfig);

		if (reconnectSocket && reconnectHandler) reconnectSocket.off('connect', reconnectHandler);
		reconnectReconciliationEpoch += 1;
		reconnectSocket = currentSocket;
		reconnectHandler = async () => {
			const reconciliationEpoch = ++reconnectReconciliationEpoch;
			const currentChatId = get(chatId);
			const pendingReplyIds = Object.entries(history.messages)
				.filter(([, message]) => isPendingAssistantReply(message))
				.map(([messageId]) => messageId);
			if (!pendingReplyIds.length) {
				taskIds = null;
				return;
			}
			if (typeof currentSocket?.id !== 'string') return;

			if (get(temporaryChatEnabled) && isTemporaryChatId(currentChatId)) {
				try {
					const resumed = await resumeTemporaryChat(
						localStorage.token,
						currentChatId,
						currentSocket.id
					);
					taskIds = mergeTaskIds(taskIds, resumed);
				} catch (error) {
					// A completion can finish before Socket.IO reconnects. In that case
					// there is no active volatile task left to resume.
					console.debug('Temporary chat resume unavailable', error);
				}
				return;
			}

			if (!currentChatId || isEphemeralChatId(currentChatId)) return;
			if (nativeCompatibility) {
				// A native-profile response whose transport disappeared cannot safely
				// resume from an unobserved byte boundary. Confirm cancellation (or that
				// the task already vanished), then make the partial answer terminal. This
				// converges across the short API-readiness race after Socket.IO reconnects
				// instead of leaving Stop and sidebar progress mounted indefinitely.
				// The socket can reconnect before the restarted API and task registry are
				// ready. Keep reconciliation alive for the existing 120 s readiness
				// budget so a late-but-valid restart cannot strand running controls.
				for (let attempt = 0; attempt < 480; attempt += 1) {
					const stillCurrent = () =>
						reconciliationEpoch === reconnectReconciliationEpoch &&
						get(chatId) === currentChatId;
					if (!stillCurrent()) return;
					const outcome = await requestSavedChatStop(
						() => stopTasksByChatId(localStorage.token, currentChatId),
						() => getTaskIdsByChatId(localStorage.token, currentChatId),
						stillCurrent
					);
					if (outcome.state === 'navigated') return;
					if (outcome.state === 'stopped' || outcome.state === 'already-finished') {
						const interruptedReplyIds = pendingReplyIds.filter((messageId) =>
							isPendingAssistantReply(history.messages[messageId])
						);
						if (!interruptedReplyIds.length) {
							taskIds = null;
							return;
						}
						const stoppedHistory = stoppedHistorySnapshot(interruptedReplyIds);
						await persistStoppedChat(currentChatId, stoppedHistory);
						if (!stillCurrent()) return;
						history = stoppedHistory;
						taskIds = null;
						await tick();
						return;
					}
					await sleep(250);
				}
				return;
			}
			for (let attempt = 0; attempt < 30; attempt += 1) {
				if (
					reconciliationEpoch !== reconnectReconciliationEpoch ||
					get(chatId) !== currentChatId
				) return;
				try {
					const activeTasks = normalizeTaskIds(
						await getTaskIdsByChatId(localStorage.token, currentChatId)
					);
					// A second reconnect or a navigation may complete while the task
					// inventory request is in flight. Never let that stale response
					// resurrect the Stop control or the sidebar progress indicator.
					if (
						reconciliationEpoch !== reconnectReconciliationEpoch ||
						get(chatId) !== currentChatId
					) return;
					if (!activeTasks.length) {
						const interruptedReplyIds = pendingReplyIds.filter((messageId) =>
							isPendingAssistantReply(history.messages[messageId])
						);
						if (!interruptedReplyIds.length) {
							taskIds = null;
							return;
						}
						const stoppedHistory = stoppedHistorySnapshot(interruptedReplyIds);
						// A reconnect after the server vanished is an interruption, not a
						// successful completion. Persist the terminal marker before hiding
						// Stop so an immediate reload cannot restore the running state.
						await persistStoppedChat(currentChatId, stoppedHistory);
						if (
							reconciliationEpoch !== reconnectReconciliationEpoch ||
							get(chatId) !== currentChatId
						) return;
						history = stoppedHistory;
						taskIds = null;
						await tick();
						return;
					}
					taskIds = activeTasks;
				} catch (error) {
					// Keep the local pending state when the task inventory cannot be
					// confirmed. This avoids offering Continue while work may still run.
					console.debug('Saved chat task reconciliation unavailable', error);
					return;
				}
				await sleep(1000);
			}
		};
		currentSocket?.on('connect', reconnectHandler);
	};

	onMount(async () => {
		console.log('mounted');
		window.addEventListener('message', onMessageHandler);
		selectionToolbarMediaQuery = window.matchMedia('(min-width: 640px)');
		selectionToolbarMediaQueryHandler = () => {
			selectionToolbarDesktop = selectionToolbarMediaQuery?.matches === true;
		};
		selectionToolbarMediaQueryHandler();
		selectionToolbarMediaQuery.addEventListener('change', selectionToolbarMediaQueryHandler);
		chatEventBindingUnsubscribers = [
			config.subscribe(updateChatEventSubscription),
			socket.subscribe(updateChatEventSubscription)
		];

		if (!$chatId) {
			chatIdUnsubscriber = chatId.subscribe(async (value) => {
				if (!value) {
					await tick(); // Wait for DOM updates
					await initNewChat();
				}
			});
		} else {
			if ($temporaryChatEnabled) {
				await goto('/');
			}
		}

		restoreDraft(chatIdProp);
		draftReady = true;

		showControls.subscribe(async (value) => {
			if (controlPane && !$mobile) {
				try {
					if (value) {
						controlPaneComponent.openPane();
					} else {
						controlPane.collapse();
					}
				} catch (e) {
					// ignore
				}
			}

			if (!value) {
				showCallOverlay.set(false);
				showOverview.set(false);
				showArtifacts.set(false);
			}
		});

		focusComposerForCurrentState();

		chats.subscribe(() => {});
	});

	onDestroy(() => {
		activeResponseChatId.set('');
		reconnectReconciliationEpoch += 1;
		chatIdUnsubscriber?.();
		chatEventBindingUnsubscribers.forEach((unsubscribe) => unsubscribe());
		chatEventBinding?.cleanup();
		if (reconnectSocket && reconnectHandler) reconnectSocket.off('connect', reconnectHandler);
		if (selectionToolbarMediaQuery && selectionToolbarMediaQueryHandler) {
			selectionToolbarMediaQuery.removeEventListener('change', selectionToolbarMediaQueryHandler);
		}
		window.removeEventListener('message', onMessageHandler);
	});

	// File upload functions

	const uploadGoogleDriveFile = async (fileData) => {
		console.log('Starting uploadGoogleDriveFile with:', {
			id: fileData.id,
			name: fileData.name,
			url: fileData.url,
			headers: {
				Authorization: `Bearer ${token}`
			}
		});

		// Validate input
		if (!fileData?.id || !fileData?.name || !fileData?.url || !fileData?.headers?.Authorization) {
			throw new Error('Invalid file data provided');
		}

		const tempItemId = uuidv4();
		const fileItem = {
			type: 'file',
			file: '',
			id: null,
			url: fileData.url,
			name: fileData.name,
			collection_name: '',
			status: 'uploading',
			error: '',
			itemId: tempItemId,
			size: 0
		};

		try {
			files = [...files, fileItem];
			console.log('Processing web file with URL:', fileData.url);

			// Configure fetch options with proper headers
			const fetchOptions = {
				headers: {
					Authorization: fileData.headers.Authorization,
					Accept: '*/*'
				},
				method: 'GET'
			};

			// Attempt to fetch the file
			console.log('Fetching file content from Google Drive...');
			const fileResponse = await fetch(fileData.url, fetchOptions);

			if (!fileResponse.ok) {
				const errorText = await fileResponse.text();
				throw new Error(`Failed to fetch file (${fileResponse.status}): ${errorText}`);
			}

			// Get content type from response
			const contentType = fileResponse.headers.get('content-type') || 'application/octet-stream';
			console.log('Response received with content-type:', contentType);

			// Convert response to blob
			console.log('Converting response to blob...');
			const fileBlob = await fileResponse.blob();

			if (fileBlob.size === 0) {
				throw new Error('Retrieved file is empty');
			}

			console.log('Blob created:', {
				size: fileBlob.size,
				type: fileBlob.type || contentType
			});

			// Create File object with proper MIME type
			const file = new File([fileBlob], fileData.name, {
				type: fileBlob.type || contentType
			});

			console.log('File object created:', {
				name: file.name,
				size: file.size,
				type: file.type
			});

			if (file.size === 0) {
				throw new Error('Created file is empty');
			}

			// Upload file to server
			console.log('Uploading file to server...');
			const uploadedFile = await uploadFile(localStorage.token, file);

			if (!uploadedFile) {
				throw new Error('Server returned null response for file upload');
			}

			console.log('File uploaded successfully:', uploadedFile);

			// Update file item with upload results
			fileItem.status = 'uploaded';
			fileItem.file = uploadedFile;
			fileItem.id = uploadedFile.id;
			fileItem.size = file.size;
			fileItem.collection_name = uploadedFile?.meta?.collection_name;
			fileItem.url = `${WEBUI_API_BASE_URL}/files/${uploadedFile.id}`;

			files = files;
			toast.success($i18n.t('File uploaded successfully'));
		} catch (e) {
			console.error('Error uploading file:', e);
			files = files.filter((f) => f.itemId !== tempItemId);
			toast.error(
				$i18n.t('Error uploading file: {{error}}', {
					error: e.message || 'Unknown error'
				})
			);
		}
	};

	const uploadWeb = async (url) => {
		console.log(url);

		const fileItem = {
			type: 'doc',
			name: url,
			collection_name: '',
			status: 'uploading',
			url: url,
			error: ''
		};

		try {
			files = [...files, fileItem];
			const res = await processWeb(localStorage.token, '', url);

			if (res) {
				fileItem.status = 'uploaded';
				fileItem.collection_name = res.collection_name;
				fileItem.file = {
					...res.file,
					...fileItem.file
				};

				files = files;
			}
		} catch (e) {
			// Remove the failed doc from the files array
			files = files.filter((f) => f.name !== url);
			toast.error(JSON.stringify(e));
		}
	};

	const uploadYoutubeTranscription = async (url) => {
		console.log(url);

		const fileItem = {
			type: 'doc',
			name: url,
			collection_name: '',
			status: 'uploading',
			context: 'full',
			url: url,
			error: ''
		};

		try {
			files = [...files, fileItem];
			const res = await processYoutubeVideo(localStorage.token, url);

			if (res) {
				fileItem.status = 'uploaded';
				fileItem.collection_name = res.collection_name;
				fileItem.file = {
					...res.file,
					...fileItem.file
				};
				files = files;
			}
		} catch (e) {
			// Remove the failed doc from the files array
			files = files.filter((f) => f.name !== url);
			toast.error(`${e}`);
		}
	};

	//////////////////////////
	// Web functions
	//////////////////////////

	const initNewChat = async () => {
		if ($page.url.searchParams.get('models')) {
			selectedModels = $page.url.searchParams.get('models')?.split(',');
		} else if ($page.url.searchParams.get('model')) {
			const urlModels = $page.url.searchParams.get('model')?.split(',');

			if (urlModels.length === 1) {
				const m = $models.find((m) => m.id === urlModels[0]);
				if (!m) {
					const modelSelectorButton = document.getElementById('model-selector-0-button');
					if (modelSelectorButton) {
						modelSelectorButton.click();
						await tick();

						const modelSelectorInput = document.getElementById('model-search-input');
						if (modelSelectorInput) {
							modelSelectorInput.focus();
							modelSelectorInput.value = urlModels[0];
							modelSelectorInput.dispatchEvent(new Event('input'));
						}
					}
				} else {
					selectedModels = urlModels;
				}
			} else {
				selectedModels = urlModels;
			}
		} else {
			if (sessionStorage.selectedModels) {
				selectedModels = JSON.parse(sessionStorage.selectedModels);
				sessionStorage.removeItem('selectedModels');
			} else {
				if ($settings?.models) {
					selectedModels = $settings?.models;
				} else if ($config?.default_models) {
					console.log($config?.default_models.split(',') ?? '');
					selectedModels = $config?.default_models.split(',');
				}
			}
		}

		selectedModels = selectedModels.filter((modelId) => $models.map((m) => m.id).includes(modelId));
		if (selectedModels.length === 0 || (selectedModels.length === 1 && selectedModels[0] === '')) {
			if ($models.length > 0) {
				selectedModels = [$models[0].id];
			} else {
				selectedModels = [''];
			}
		}

		await showControls.set(false);
		await showCallOverlay.set(false);
		await showOverview.set(false);
		await showArtifacts.set(false);

		if ($page.url.pathname.includes('/c/')) {
			window.history.replaceState(history.state, '', `/`);
		}

		autoScroll = true;

		await chatId.set('');
		await chatTitle.set('');

		history = {
			messages: {},
			currentId: null
		};

		chatFiles = [];
		params = {};

		if ($page.url.searchParams.get('youtube')) {
			uploadYoutubeTranscription(
				`https://www.youtube.com/watch?v=${$page.url.searchParams.get('youtube')}`
			);
		}
		if ($page.url.searchParams.get('web-search') === 'true') {
			webSearchEnabled = true;
		}

		if ($page.url.searchParams.get('image-generation') === 'true') {
			imageGenerationEnabled = true;
		}

		if ($page.url.searchParams.get('tools')) {
			selectedToolIds = $page.url.searchParams
				.get('tools')
				?.split(',')
				.map((id) => id.trim())
				.filter((id) => id);
		} else if ($page.url.searchParams.get('tool-ids')) {
			selectedToolIds = $page.url.searchParams
				.get('tool-ids')
				?.split(',')
				.map((id) => id.trim())
				.filter((id) => id);
		}

		if ($page.url.searchParams.get('call') === 'true') {
			showCallOverlay.set(true);
			showControls.set(true);
		}

		if ($page.url.searchParams.get('q')) {
			prompt = $page.url.searchParams.get('q') ?? '';

			if (prompt) {
				await tick();
				submitPrompt(prompt);
			}
		}

		selectedModels = selectedModels.map((modelId) =>
			$models.map((m) => m.id).includes(modelId) ? modelId : ''
		);

		const userSettings = await getUserSettings(localStorage.token);

		if (userSettings) {
			settings.set(userSettings.ui);
		} else {
			settings.set(JSON.parse(localStorage.getItem('settings') ?? '{}'));
		}

		setTimeout(focusComposerForCurrentState, 0);
	};

	const loadChat = async () => {
		const requestedChatId = chatIdProp;
		chatId.set(requestedChatId);
		taskIds = null;
		let fetchedChat;
		try {
			fetchedChat = await getChatById(localStorage.token, requestedChatId);
		} catch (error) {
			if (chatResultMatchesCurrent(requestedChatId, $chatId)) await goto('/');
			return null;
		}
		if (!chatResultMatchesCurrent(requestedChatId, $chatId)) return null;
		chat = fetchedChat;

		if (chat) {
			const loadedTags = await getTagsById(localStorage.token, requestedChatId).catch(async (error) => {
				return [];
			});
			if (!chatResultMatchesCurrent(requestedChatId, $chatId)) return null;
			tags = loadedTags;

			const chatContent = chat.chat;

			if (chatContent) {
				console.log(chatContent);

				selectedModels =
					(chatContent?.models ?? undefined) !== undefined
						? chatContent.models
						: [chatContent.models ?? ''];
				history =
					(chatContent?.history ?? undefined) !== undefined
						? chatContent.history
						: convertMessagesToHistory(chatContent.messages);

				chatTitle.set(chatContent.title);

				const userSettings = await getUserSettings(localStorage.token);
				if (!chatResultMatchesCurrent(requestedChatId, $chatId)) return null;

				if (userSettings) {
					await settings.set(userSettings.ui);
				} else {
					await settings.set(JSON.parse(localStorage.getItem('settings') ?? '{}'));
				}
				if (!chatResultMatchesCurrent(requestedChatId, $chatId)) return null;

				params = chatContent?.params ?? {};
				chatFiles = chatContent?.files ?? [];

				autoScroll = true;
				await tick();
				if (!chatResultMatchesCurrent(requestedChatId, $chatId)) return null;

				const taskRes = await getTaskIdsByChatId(localStorage.token, requestedChatId).catch((error) => {
					return null;
				});

				if (chatResultMatchesCurrent(requestedChatId, $chatId)) {
					const reconciled = reconcileLoadedChatTaskState(history, taskRes);
					history = reconciled.history;
					taskIds = reconciled.taskIds;
					if (taskIds?.length && reconnectHandler) void reconnectHandler();
				}

				await tick();

				return true;
			} else {
				return null;
			}
		}
	};

	const scrollToBottom = async () => {
		await tick();
		if (messagesContainerElement) {
			messagesContainerElement.scrollTop = messagesContainerElement.scrollHeight;
		}
	};
	const chatCompletedHandler = async (chatId, modelId, responseMessageId, messages) => {
		const res = await chatCompleted(localStorage.token, {
			model: modelId,
			messages: messages.map((m) => ({
				id: m.id,
				role: m.role,
				content: m.content,
				info: m.info ? m.info : undefined,
				timestamp: m.timestamp,
				...(m.usage ? { usage: m.usage } : {}),
				...(m.sources ? { sources: m.sources } : {})
			})),
			model_item: $models.find((m) => m.id === modelId),
			chat_id: chatId,
			session_id: $socket?.id,
			id: responseMessageId
		}).catch((error) => {
			toast.error(`${error}`);
			messages.at(-1).error = { content: error };

			return null;
		});

		if (res !== null && res.messages) {
			// Update chat history with the new messages
			for (const message of res.messages) {
				if (message?.id) {
					// Add null check for message and message.id
					history.messages[message.id] = {
						...history.messages[message.id],
						...(history.messages[message.id].content !== message.content
							? { originalContent: history.messages[message.id].content }
							: {}),
						...message
					};
				}
			}
		}

		await tick();

		if ($chatId == chatId) {
			if (!$temporaryChatEnabled) {
				chat = await updateChatById(localStorage.token, chatId, {
					models: selectedModels,
					messages: messages,
					history: history,
					params: params,
					files: chatFiles
				});

				currentChatPage.set(1);
				await chats.set(await getChatList(localStorage.token, $currentChatPage));
			}
		}

		taskIds = null;
	};

	const chatActionHandler = async (chatId, actionId, modelId, responseMessageId, event = null) => {
		const messages = createMessagesList(history, responseMessageId);

		const res = await chatAction(localStorage.token, actionId, {
			model: modelId,
			messages: messages.map((m) => ({
				id: m.id,
				role: m.role,
				content: m.content,
				info: m.info ? m.info : undefined,
				timestamp: m.timestamp,
				...(m.sources ? { sources: m.sources } : {})
			})),
			...(event ? { event: event } : {}),
			model_item: $models.find((m) => m.id === modelId),
			chat_id: chatId,
			session_id: $socket?.id,
			id: responseMessageId
		}).catch((error) => {
			toast.error(`${error}`);
			messages.at(-1).error = { content: error };
			return null;
		});

		if (res !== null && res.messages) {
			// Update chat history with the new messages
			for (const message of res.messages) {
				history.messages[message.id] = {
					...history.messages[message.id],
					...(history.messages[message.id].content !== message.content
						? { originalContent: history.messages[message.id].content }
						: {}),
					...message
				};
			}
		}

		if ($chatId == chatId) {
			if (!$temporaryChatEnabled) {
				chat = await updateChatById(localStorage.token, chatId, {
					models: selectedModels,
					messages: messages,
					history: history,
					params: params,
					files: chatFiles
				});

				currentChatPage.set(1);
				await chats.set(await getChatList(localStorage.token, $currentChatPage));
			}
		}
	};

	const getChatEventEmitter = async (modelId: string, chatId: string = '') => {
		return setInterval(() => {
			$socket?.emit('usage', {
				action: 'chat',
				model: modelId,
				chat_id: chatId
			});
		}, 1000);
	};

	const createMessagePair = async (userPrompt) => {
		prompt = '';
		if (selectedModels.length === 0) {
			toast.error($i18n.t('Model not selected'));
		} else {
			const modelId = selectedModels[0];
			const model = $models.filter((m) => m.id === modelId).at(0);

			const messages = createMessagesList(history, history.currentId);
			const parentMessage = messages.length !== 0 ? messages.at(-1) : null;

			const userMessageId = uuidv4();
			const responseMessageId = uuidv4();

			const userMessage = {
				id: userMessageId,
				parentId: parentMessage ? parentMessage.id : null,
				childrenIds: [responseMessageId],
				role: 'user',
				content: userPrompt ? userPrompt : `[PROMPT] ${userMessageId}`,
				timestamp: Math.floor(Date.now() / 1000)
			};

			const responseMessage = {
				id: responseMessageId,
				parentId: userMessageId,
				childrenIds: [],
				role: 'assistant',
				content: `[RESPONSE] ${responseMessageId}`,
				done: true,

				model: modelId,
				modelName: model.name ?? model.id,
				modelIdx: 0,
				timestamp: Math.floor(Date.now() / 1000)
			};

			if (parentMessage) {
				parentMessage.childrenIds.push(userMessageId);
				history.messages[parentMessage.id] = parentMessage;
			}
			history.messages[userMessageId] = userMessage;
			history.messages[responseMessageId] = responseMessage;

			history.currentId = responseMessageId;

			await tick();

			if (autoScroll) {
				scrollToBottom();
			}

			if (messages.length === 0) {
				await initChatHandler(history);
			} else {
				await saveChatHandler($chatId, history);
			}
		}
	};

	const addMessages = async ({ modelId, parentId, messages }) => {
		const model = $models.filter((m) => m.id === modelId).at(0);

		let parentMessage = history.messages[parentId];
		let currentParentId = parentMessage ? parentMessage.id : null;
		for (const message of messages) {
			let messageId = uuidv4();

			if (message.role === 'user') {
				const userMessage = {
					id: messageId,
					parentId: currentParentId,
					childrenIds: [],
					timestamp: Math.floor(Date.now() / 1000),
					...message
				};

				if (parentMessage) {
					parentMessage.childrenIds.push(messageId);
					history.messages[parentMessage.id] = parentMessage;
				}

				history.messages[messageId] = userMessage;
				parentMessage = userMessage;
				currentParentId = messageId;
			} else {
				const responseMessage = {
					id: messageId,
					parentId: currentParentId,
					childrenIds: [],
					done: true,
					model: model.id,
					modelName: model.name ?? model.id,
					modelIdx: 0,
					timestamp: Math.floor(Date.now() / 1000),
					...message
				};

				if (parentMessage) {
					parentMessage.childrenIds.push(messageId);
					history.messages[parentMessage.id] = parentMessage;
				}

				history.messages[messageId] = responseMessage;
				parentMessage = responseMessage;
				currentParentId = messageId;
			}
		}

		history.currentId = currentParentId;
		await tick();

		if (autoScroll) {
			scrollToBottom();
		}

		if (messages.length === 0) {
			await initChatHandler(history);
		} else {
			await saveChatHandler($chatId, history);
		}
	};

	const settlePendingResponseStatuses = (message) => {
		if (Array.isArray(message.statusHistory)) {
			message.statusHistory = message.statusHistory.filter((status) => status?.done !== false);
		}
		if (message.status?.done === false) {
			delete message.status;
		}
	};

	const clearStoppedResponseStatus = (message) => {
		if (Array.isArray(message.statusHistory)) {
			message.statusHistory = message.statusHistory.filter(
				(status) => status?.action !== 'response_stopped'
			);
		}
		if (message.status?.action === 'response_stopped') {
			delete message.status;
		}
	};

	const clearStoppedAnnotation = (targetChatId, currentChatId, messageId, documentRef) => {
		if (!targetChatId || targetChatId !== currentChatId || !messageId || !documentRef?.getElementById) {
			return;
		}
		const messageElement = documentRef.getElementById(`message-${messageId}`);
		const annotation = messageElement?.querySelector?.('.atlas-stop-mark');
		if (typeof annotation?.remove === 'function') annotation.remove();
	};

	const chatCompletionEventHandler = async (data, message, chatId) => {
		const { id, done, choices, content, sources, selected_model_id, error, usage } = data;
		if (id) {
			message.responseId = id;
		}

		if (error) {
			await handleOpenAIError(error, message);
		}

		if (sources) {
			message.sources = sources;
		}

		if (choices) {
			if (choices[0]?.message?.content) {
				// Non-stream response
				message.content += choices[0]?.message?.content;
			} else {
				// Stream response
				let value = choices[0]?.delta?.content ?? '';
				if (message.content == '' && value == '\n') {
					console.log('Empty response');
				} else {
					message.content += value;

					if (navigator.vibrate && ($settings?.hapticFeedback ?? false)) {
						navigator.vibrate(5);
					}

					// Emit chat event for TTS
					const messageContentParts = getMessageContentParts(
						message.content,
						$config?.audio?.tts?.split_on ?? 'punctuation'
					);
					messageContentParts.pop();

					// dispatch only last sentence and make sure it hasn't been dispatched before
					if (
						messageContentParts.length > 0 &&
						messageContentParts[messageContentParts.length - 1] !== message.lastSentence
					) {
						message.lastSentence = messageContentParts[messageContentParts.length - 1];
						eventTarget.dispatchEvent(
							new CustomEvent('chat', {
								detail: {
									id: message.id,
									content: messageContentParts[messageContentParts.length - 1]
								}
							})
						);
					}
				}
			}
		}

		if (content) {
			// REALTIME_CHAT_SAVE is disabled
			message.content = content;

			if (navigator.vibrate && ($settings?.hapticFeedback ?? false)) {
				navigator.vibrate(5);
			}

			// Emit chat event for TTS
			const messageContentParts = getMessageContentParts(
				message.content,
				$config?.audio?.tts?.split_on ?? 'punctuation'
			);
			messageContentParts.pop();

			// dispatch only last sentence and make sure it hasn't been dispatched before
			if (
				messageContentParts.length > 0 &&
				messageContentParts[messageContentParts.length - 1] !== message.lastSentence
			) {
				message.lastSentence = messageContentParts[messageContentParts.length - 1];
				eventTarget.dispatchEvent(
					new CustomEvent('chat', {
						detail: {
							id: message.id,
							content: messageContentParts[messageContentParts.length - 1]
						}
					})
				);
			}
		}

		if (selected_model_id) {
			message.selectedModelId = selected_model_id;
			message.arena = true;
		}

		if (usage) {
			message.usage = usage;
		}

		history.messages[message.id] = message;

		if (done) {
			settlePendingResponseStatuses(message);
			message.done = true;

			if ($settings.responseAutoCopy) {
				copyToClipboard(message.content);
			}

			if ($settings.responseAutoPlayback && !$showCallOverlay) {
				await tick();
				document.getElementById(`speak-button-${message.id}`)?.click();
			}

			// Emit chat event for TTS
			let lastMessageContentPart =
				getMessageContentParts(message.content, $config?.audio?.tts?.split_on ?? 'punctuation')?.at(
					-1
				) ?? '';
			if (lastMessageContentPart) {
				eventTarget.dispatchEvent(
					new CustomEvent('chat', {
						detail: { id: message.id, content: lastMessageContentPart }
					})
				);
			}
			eventTarget.dispatchEvent(
				new CustomEvent('chat:finish', {
					detail: {
						id: message.id,
						content: message.content
					}
				})
			);

			history.messages[message.id] = message;
			await chatCompletedHandler(
				chatId,
				message.model,
				message.id,
				createMessagesList(history, message.id)
			);
		}

		console.log(data);
		if (autoScroll) {
			scrollToBottom();
		}
	};

	//////////////////////////
	// Chat functions
	//////////////////////////

	const submitPrompt = async (userPrompt, { _raw = false } = {}) => {
		console.log('submitPrompt', userPrompt, $chatId);

		const messages = createMessagesList(history, history.currentId);
		const _selectedModels = selectedModels.map((modelId) =>
			$models.map((m) => m.id).includes(modelId) ? modelId : ''
		);
		if (JSON.stringify(selectedModels) !== JSON.stringify(_selectedModels)) {
			selectedModels = _selectedModels;
		}

		if (userPrompt === '' && files.length === 0) {
			toast.error($i18n.t('Please enter a prompt'));
			return;
		}
		if (selectedModels.includes('')) {
			toast.error($i18n.t('Model not selected'));
			return;
		}

		if (messages.length != 0 && messages.at(-1).done != true) {
			// Response not done
			return;
		}
		if (messages.length != 0 && messages.at(-1).error && !messages.at(-1).content) {
			// Error in response
			toast.error($i18n.t(`Oops! There was an error in the previous response.`));
			return;
		}
		if (
			files.length > 0 &&
			files.filter((file) => file.type !== 'image' && file.status === 'uploading').length > 0
		) {
			toast.error(
				$i18n.t(`Oops! There are files still uploading. Please wait for the upload to complete.`)
			);
			return;
		}
		if (
			($config?.file?.max_count ?? null) !== null &&
			files.length + chatFiles.length > $config?.file?.max_count
		) {
			toast.error(
				$i18n.t(`You can only chat with a maximum of {{maxCount}} file(s) at a time.`, {
					maxCount: $config?.file?.max_count
				})
			);
			return;
		}

		prompt = '';

		// Reset chat input textarea
		if (!($settings?.richTextInput ?? true)) {
			const chatInputElement = document.getElementById('chat-input');

			if (chatInputElement) {
				await tick();
				chatInputElement.style.height = '';
			}
		}

		const _files = JSON.parse(JSON.stringify(files));
		chatFiles.push(..._files.filter((item) => ['doc', 'file', 'collection'].includes(item.type)));
		chatFiles = chatFiles.filter(
			// Remove duplicates
			(item, index, array) =>
				array.findIndex((i) => JSON.stringify(i) === JSON.stringify(item)) === index
		);

		files = [];
		prompt = '';

		// Create user message
		let userMessageId = uuidv4();
		let userMessage = {
			id: userMessageId,
			parentId: messages.length !== 0 ? messages.at(-1).id : null,
			childrenIds: [],
			role: 'user',
			content: userPrompt,
			files: _files.length > 0 ? _files : undefined,
			timestamp: Math.floor(Date.now() / 1000), // Unix epoch
			models: selectedModels
		};

		// Add message to history and Set currentId to messageId
		history.messages[userMessageId] = userMessage;
		history.currentId = userMessageId;

		// Append messageId to childrenIds of parent message
		if (messages.length !== 0) {
			history.messages[messages.at(-1).id].childrenIds.push(userMessageId);
		}

		// focus on chat input
		const chatInput = document.getElementById('chat-input');
		chatInput?.focus();

		saveSessionSelectedModels();
		clearChatDraft(localStorage, draftContext($chatId));

		await sendPrompt(history, userPrompt, userMessageId, { newChat: true });
	};

	const sendPrompt = async (
		_history,
		prompt: string,
		parentId: string,
		{ modelId = null, modelIdx = null, newChat = false } = {}
	) => {
		if (autoScroll) {
			scrollToBottom();
		}

		let _chatId = JSON.parse(JSON.stringify($chatId));
		_history = JSON.parse(JSON.stringify(_history));

		const responseMessageIds: Record<PropertyKey, string> = {};
		// If modelId is provided, use it, else use selected model
		let selectedModelIds = modelId
			? [modelId]
			: atSelectedModel !== undefined
				? [atSelectedModel.id]
				: selectedModels;

		// Create response messages for each selected model
		for (const [_modelIdx, modelId] of selectedModelIds.entries()) {
			const model = $models.filter((m) => m.id === modelId).at(0);

			if (model) {
				let responseMessageId = uuidv4();
				let responseMessage = {
					parentId: parentId,
					id: responseMessageId,
					childrenIds: [],
					role: 'assistant',
					content: '',
					model: model.id,
					modelName: model.name ?? model.id,
					modelIdx: modelIdx ? modelIdx : _modelIdx,
					userContext: null,
					timestamp: Math.floor(Date.now() / 1000) // Unix epoch
				};

				// Add message to history and Set currentId to messageId
				history.messages[responseMessageId] = responseMessage;
				history.currentId = responseMessageId;

				// Append messageId to childrenIds of parent message
				if (parentId !== null && history.messages[parentId]) {
					// Add null check before accessing childrenIds
					history.messages[parentId].childrenIds = [
						...history.messages[parentId].childrenIds,
						responseMessageId
					];
				}

				responseMessageIds[`${modelId}-${modelIdx ? modelIdx : _modelIdx}`] = responseMessageId;
			}
		}
		history = history;

		// Create new chat if newChat is true and first user message
		if (newChat && _history.messages[_history.currentId].parentId === null) {
			_chatId = await initChatHandler(_history);
		}

		await tick();

		_history = JSON.parse(JSON.stringify(history));
		// Save chat after all messages have been created
		await saveChatHandler(_chatId, _history);

		await Promise.all(
			selectedModelIds.map(async (modelId, _modelIdx) => {
				console.log('modelId', modelId);
				const model = $models.filter((m) => m.id === modelId).at(0);

				if (model) {
					const messages = createMessagesList(_history, parentId);
					// If there are image files, check if model is vision capable
					const hasImages = messages.some((message) =>
						message.files?.some((file) => file.type === 'image')
					);

					if (hasImages && !(model.info?.meta?.capabilities?.vision ?? true)) {
						toast.error(
							$i18n.t('Model {{modelName}} is not vision capable', {
								modelName: model.name ?? model.id
							})
						);
					}

					let responseMessageId =
						responseMessageIds[`${modelId}-${modelIdx ? modelIdx : _modelIdx}`];
					let responseMessage = _history.messages[responseMessageId];

					let userContext = null;
					if ($settings?.memory ?? false) {
						if (userContext === null) {
							const res = await queryMemory(localStorage.token, prompt).catch((error) => {
								toast.error(`${error}`);
								return null;
							});
							if (res) {
								if (res.documents[0].length > 0) {
									userContext = res.documents[0].reduce((acc, doc, index) => {
										const createdAtTimestamp = res.metadatas[0][index].created_at;
										const createdAtDate = new Date(createdAtTimestamp * 1000)
											.toISOString()
											.split('T')[0];
										return `${acc}${index + 1}. [${createdAtDate}]. ${doc}\n`;
									}, '');
								}

								console.log(userContext);
							}
						}
					}
					responseMessage.userContext = userContext;

					const chatEventEmitter = await getChatEventEmitter(model.id, _chatId);

					scrollToBottom();
					await sendPromptSocket(_history, model, responseMessageId, _chatId);

					if (chatEventEmitter) clearInterval(chatEventEmitter);
				} else {
					toast.error($i18n.t(`Model {{modelId}} not found`, { modelId }));
				}
			})
		);

		currentChatPage.set(1);
		chats.set(await getChatList(localStorage.token, $currentChatPage));
	};

	const sendPromptSocket = async (_history, model, responseMessageId, _chatId) => {
		const responseMessage = _history.messages[responseMessageId];
		const userMessage = _history.messages[responseMessage.parentId];
		let connectedSocket;
		try {
			connectedSocket = await waitForConnectedSocket(get(socket));
			await confirmConnectedSocketUser(connectedSocket, localStorage.token);
		} catch (_error) {
			if (!chatResultMatchesCurrent(_chatId, $chatId)) return;
			const content = 'The server connection did not recover. Please retry.';
			toast.error($i18n.t(content));
			responseMessage.error = { content };
			responseMessage.done = true;
			history.messages[responseMessageId] = responseMessage;
			history.currentId = responseMessageId;
			return;
		}
		if (!chatResultMatchesCurrent(_chatId, $chatId)) return;

		let files = JSON.parse(JSON.stringify(chatFiles));
		files.push(
			...(userMessage?.files ?? []).filter((item) =>
				['doc', 'file', 'collection'].includes(item.type)
			),
			...(responseMessage?.files ?? []).filter((item) => ['web_search_results'].includes(item.type))
		);
		// Remove duplicates
		files = files.filter(
			(item, index, array) =>
				array.findIndex((i) => JSON.stringify(i) === JSON.stringify(item)) === index
		);

		scrollToBottom();
		eventTarget.dispatchEvent(
			new CustomEvent('chat:start', {
				detail: {
					id: responseMessageId
				}
			})
		);
		await tick();

		const stream =
			model?.info?.params?.stream_response ??
			$settings?.params?.stream_response ??
			params?.stream_response ??
			true;

		let messages = [
			params?.system || $settings.system || (responseMessage?.userContext ?? null)
				? {
						role: 'system',
						content: `${promptTemplate(
							params?.system ?? $settings?.system ?? '',
							$user?.name,
							$settings?.userLocation
								? await getAndUpdateUserLocation(localStorage.token).catch((err) => {
										console.error(err);
										return undefined;
									})
								: undefined
						)}${
							(responseMessage?.userContext ?? null)
								? `\n\nUser Context:\n${responseMessage?.userContext ?? ''}`
								: ''
						}`
					}
				: undefined,
			...createMessagesList(_history, responseMessageId).map((message) => ({
				...message,
				content: processDetails(message.content)
			}))
		].filter((message) => message);

		messages = messages
			.map((message, idx, arr) => ({
				role: message.role,
				...((message.files?.filter((file) => file.type === 'image').length > 0 ?? false) &&
				message.role === 'user'
					? {
							content: [
								{
									type: 'text',
									text: message?.merged?.content ?? message.content
								},
								...message.files
									.filter((file) => file.type === 'image')
									.map((file) => ({
										type: 'image_url',
										image_url: {
											url: file.url
										}
									}))
							]
						}
					: {
							content: message?.merged?.content ?? message.content
						})
			}))
			.filter((message) => message?.role === 'user' || message?.content?.trim());

		const res = await generateOpenAIChatCompletion(
			localStorage.token,
			{
				stream: stream,
				model: model.id,
				messages: messages,
				params: {
					...$settings?.params,
					...params,

					format: $settings.requestFormat ?? undefined,
					keep_alive: $settings.keepAlive ?? undefined,
					stop:
						(params?.stop ?? $settings?.params?.stop ?? undefined)
							? (params?.stop.split(',').map((token) => token.trim()) ?? $settings.params.stop).map(
									(str) => decodeURIComponent(JSON.parse('"' + str.replace(/\"/g, '\\"') + '"'))
								)
							: undefined
				},

				files: (files?.length ?? 0) > 0 ? files : undefined,
				tool_ids: selectedToolIds.length > 0 ? selectedToolIds : undefined,
				tool_servers: $toolServers,

				features: {
					image_generation:
						$config?.features?.enable_image_generation &&
						($user?.role === 'admin' || $user?.permissions?.features?.image_generation)
							? imageGenerationEnabled
							: false,
					code_interpreter:
						$config?.features?.enable_code_interpreter &&
						($user?.role === 'admin' || $user?.permissions?.features?.code_interpreter)
							? codeInterpreterEnabled
							: false,
					web_search:
						$config?.features?.enable_web_search &&
						($user?.role === 'admin' || $user?.permissions?.features?.web_search)
							? webSearchEnabled || ($settings?.webSearch ?? false) === 'always'
							: false
				},
				variables: {
					...getPromptVariables(
						$user?.name,
						$settings?.userLocation
							? await getAndUpdateUserLocation(localStorage.token).catch((err) => {
									console.error(err);
									return undefined;
								})
							: undefined,
						$settings?.variables
					)
				},
				model_item: $models.find((m) => m.id === model.id),

				session_id: connectedSocket.id,
				chat_id: $chatId,
				id: responseMessageId,

				...(shouldRequestInitialChatTasks({
					temporary: $temporaryChatEnabled,
					title: $chatTitle,
					messageCount: messages.length,
					selectedModelMatches: selectedModels[0] === model.id || atSelectedModel !== undefined
				}) &&
				(messages.length == 1 ||
					(messages.length == 2 &&
						messages.at(0)?.role === 'system' &&
						messages.at(1)?.role === 'user'))
					? {
							background_tasks: {
								title_generation: $settings?.title?.auto ?? true,
								tags_generation: $settings?.autoTags ?? true
							}
						}
					: {}),

				...(stream && (model.info?.meta?.capabilities?.usage ?? false)
					? {
							stream_options: {
								include_usage: true
							}
						}
					: {})
			},
			`${WEBUI_BASE_URL}/api`
		).catch(async (error) => {
			if (!chatResultMatchesCurrent(_chatId, $chatId)) return null;
			toast.error(`${error}`);

			responseMessage.error = {
				content: error
			};
			responseMessage.done = true;

			history.messages[responseMessageId] = responseMessage;
			history.currentId = responseMessageId;
			return null;
		});

		if (res) {
			if (!chatResultMatchesCurrent(_chatId, $chatId)) return;
			if (res.error) {
				await handleOpenAIError(res.error, responseMessage);
			} else if (!responseMessage.done) {
				const updatedTaskIds = mergeTaskIds(taskIds, res);
				if (updatedTaskIds.length > 0) {
					taskIds = updatedTaskIds;
				}
			}
		}

		await tick();
		scrollToBottom();
	};

	const handleOpenAIError = async (error, responseMessage) => {
		let errorMessage = '';
		let innerError;

		if (error) {
			innerError = error;
		}

		console.error(innerError);
		if ('detail' in innerError) {
			// FastAPI error
			toast.error(innerError.detail);
			errorMessage = innerError.detail;
		} else if ('error' in innerError) {
			// OpenAI error
			if ('message' in innerError.error) {
				toast.error(innerError.error.message);
				errorMessage = innerError.error.message;
			} else {
				toast.error(innerError.error);
				errorMessage = innerError.error;
			}
		} else if ('message' in innerError) {
			// OpenAI error
			toast.error(innerError.message);
			errorMessage = innerError.message;
		}

		responseMessage.error = {
			content: $i18n.t(`Uh-oh! There was an issue with the response.`) + '\n' + errorMessage
		};
		responseMessage.done = true;

		if (responseMessage.statusHistory) {
			responseMessage.statusHistory = responseMessage.statusHistory.filter(
				(status) => status.action !== 'knowledge_search'
			);
		}

		history.messages[responseMessage.id] = responseMessage;
	};

	const markCurrentResponsesDone = (recordStopped, responseIds) => {
		let changed = false;
		for (const messageId of responseIds) {
			const message = history.messages[messageId];
			if (!message || message.done === true) continue;
			if (recordStopped) {
				const statuses = Array.isArray(message.statusHistory) ? message.statusHistory : message.status ? [message.status] : [];
				if (!statuses.some((status) => status && status.action === 'response_stopped')) {
					message.statusHistory = [...statuses, { action: 'response_stopped', description: 'Response stopped', done: true }];
				}
			}
			message.done = true;
			changed = true;
		}
		history = { ...history, messages: { ...history.messages } };
		if (autoScroll) scrollToBottom();
		return changed;
	};

	const captureResponseStates = (responseIds) =>
		responseIds.map((messageId) => {
			const message = history.messages[messageId];
			return {
				messageId,
				done: message?.done,
				hasStatus: Object.prototype.hasOwnProperty.call(message ?? {}, 'status'),
				status: message?.status,
				hasStatusHistory: Object.prototype.hasOwnProperty.call(message ?? {}, 'statusHistory'),
				statusHistory: Array.isArray(message?.statusHistory) ? [...message.statusHistory] : message?.statusHistory
			};
		});

	const restoreResponseStates = (snapshots, forceDone = false) => {
		const messages = { ...history.messages };
		for (const snapshot of snapshots) {
			const message = messages[snapshot.messageId];
			if (!message) continue;
			const restored = { ...message, done: forceDone ? true : snapshot.done };
			if (snapshot.hasStatus) restored.status = snapshot.status;
			else delete restored.status;
			if (snapshot.hasStatusHistory) restored.statusHistory = snapshot.statusHistory;
			else delete restored.statusHistory;
			messages[snapshot.messageId] = restored;
		}
		history = { ...history, messages };
	};

	const persistStoppedChat = async (targetChatId, stoppedHistory) => {
		if (!chatResultMatchesCurrent(targetChatId, $chatId)) return false;
		const historySnapshot = JSON.parse(JSON.stringify(stoppedHistory));
		const firstUserMessage = Object.values(historySnapshot.messages ?? {}).find(
			(message) => message?.role === 'user' && typeof message?.content === 'string'
		);
		const interruptedTitle =
			nativeCompatibility && (!$chatTitle || $chatTitle === $i18n.t('New Chat'))
				? firstUserMessage?.content?.replace(/\s+/g, ' ').trim()
				: null;
		if (interruptedTitle) await chatTitle.set(interruptedTitle);
		try {
			await updateChatById(localStorage.token, targetChatId, {
				models: [...selectedModels], history: historySnapshot,
				messages: createMessagesList(historySnapshot, historySnapshot.currentId),
				params: JSON.parse(JSON.stringify(params || {})), files: JSON.parse(JSON.stringify(chatFiles || [])),
				...(interruptedTitle ? { title: interruptedTitle } : {})
			});
			if (interruptedTitle) {
				currentChatPage.set(1);
				await chats.set(await getChatList(localStorage.token, $currentChatPage));
			}
			return true;
		} catch (error) {
			if (chatResultMatchesCurrent(targetChatId, $chatId)) {
				toast.error('The response stopped, but its status could not be saved.');
			}
			return false;
		}
	};

	const stoppedHistorySnapshot = (responseIds) => {
		const stoppedHistory = JSON.parse(JSON.stringify(history));
		for (const messageId of responseIds) {
			const message = stoppedHistory.messages?.[messageId];
			if (!message) continue;
			const statuses = Array.isArray(message.statusHistory)
				? message.statusHistory.filter((status) => status?.action !== 'response_stopped')
				: message.status
					? message.status.action === 'response_stopped'
						? []
						: [message.status]
					: [];
			// Preserve the last in-progress reasoning/status record exactly. Native
			// rendering selects it as the visible context while response_stopped is
			// the durable terminal marker used by controls and restart recovery.
			delete message.status;
			message.statusHistory = [
				...statuses,
				{ action: 'response_stopped', description: 'Response stopped', done: true }
			];
			message.done = true;
		}
		return stoppedHistory;
	};

	const stopResponse = async () => {
		const stoppingChatId = $chatId;
		const ids = normalizeTaskIds({ task_ids: taskIds });
		if (!stoppingChatId) return;
		// A reconnect inventory request may already be in flight. Invalidate it
		// before applying the terminal stopped state so a stale response cannot
		// resurrect taskIds, the Stop control, or the sidebar spinner.
		reconnectReconciliationEpoch += 1;
		const responseAtStop = history.messages[history.currentId];
		const parentAtStop = responseAtStop?.parentId ? history.messages[responseAtStop.parentId] : null;
		const stoppingResponseIds = (parentAtStop?.childrenIds ?? [history.currentId]).filter(
			(id) => history.messages[id]?.role === 'assistant' && history.messages[id]?.done !== true
		);
		const currentIdAtStop = history.currentId;
		const taskIdsBeforeStop = taskIds;

		const savedChat = !$temporaryChatEnabled && !isEphemeralChatId(stoppingChatId);
		const ownerScopedContext = savedChat || isEphemeralChatId(stoppingChatId);
		if (ownerScopedContext) {
			const outcome = await requestSavedChatStop(
				() => stopTasksByChatId(localStorage.token, stoppingChatId),
				() => getTaskIdsByChatId(localStorage.token, stoppingChatId),
				() => chatResultMatchesCurrent(stoppingChatId, $chatId)
			);
			if (outcome.state === 'navigated') return;
			if (outcome.state === 'error') {
				toast.error(`${outcome.error}`);
				return;
			}
			if (outcome.state === 'uncertain') {
				const remainingIds = normalizeTaskIds(outcome.taskListResponse);
				taskIds = remainingIds.length ? remainingIds : taskIdsBeforeStop;
				toast.error('The response may still be running. Try stopping it again.');
				return;
			}
			const settledStop = outcome.state === 'stopped' || outcome.state === 'already-finished';
			if (!settledStop || history.currentId !== currentIdAtStop) return;
			const stoppedHistory = stoppedHistorySnapshot(stoppingResponseIds);
			// Keep the running controls visible until the terminal marker is durable.
			// Atlas reloads as soon as Stop disappears; publishing the local terminal
			// state before this await made that reload race the database write.
			if (savedChat) await persistStoppedChat(stoppingChatId, stoppedHistory);
			if (!chatResultMatchesCurrent(stoppingChatId, $chatId) || history.currentId !== currentIdAtStop) return;
			history = stoppedHistory;
			taskIds = null;
			return;
		}

		if (ids.length === 0) return;
		for (const taskId of ids) {
			let result;
			try {
				result = await stopTask(localStorage.token, taskId);
			} catch (error) {
				if (chatResultMatchesCurrent(stoppingChatId, $chatId)) {
					toast.error(`${error}`);
				}
				return;
			}
			if (!chatResultMatchesCurrent(stoppingChatId, $chatId)) return;
			if (result?.status !== true) {
				toast.error('The response may still be running. Try stopping it again.');
				return;
			}
		}
		if (!chatResultMatchesCurrent(stoppingChatId, $chatId)) return;
		markCurrentResponsesDone(true, stoppingResponseIds);
		taskIds = null;
	};

	const submitMessage = async (parentId, prompt) => {
		let userPrompt = prompt;
		let userMessageId = uuidv4();

		let userMessage = {
			id: userMessageId,
			parentId: parentId,
			childrenIds: [],
			role: 'user',
			content: userPrompt,
			models: selectedModels
		};

		if (parentId !== null) {
			history.messages[parentId].childrenIds = [
				...history.messages[parentId].childrenIds,
				userMessageId
			];
		}

		history.messages[userMessageId] = userMessage;
		history.currentId = userMessageId;

		await tick();

		if (autoScroll) {
			scrollToBottom();
		}

		await sendPrompt(history, userPrompt, userMessageId);
	};

	const regenerateResponse = async (message) => {
		console.log('regenerateResponse');

		if (history.currentId) {
			let userMessage = history.messages[message.parentId];
			let userPrompt = userMessage.content;

			if (autoScroll) {
				scrollToBottom();
			}

			if ((userMessage?.models ?? [...selectedModels]).length == 1) {
				// If user message has only one model selected, sendPrompt automatically selects it for regeneration
				await sendPrompt(history, userPrompt, userMessage.id);
			} else {
				// If there are multiple models selected, use the model of the response message for regeneration
				// e.g. many model chat
				await sendPrompt(history, userPrompt, userMessage.id, {
					modelId: message.model,
					modelIdx: message.modelIdx
				});
			}
		}
	};

	const continueResponse = async () => {
		console.log('continueResponse');
		const _chatId = JSON.parse(JSON.stringify($chatId));

		if (history.currentId && history.messages[history.currentId].done == true) {
			const responseMessage = history.messages[history.currentId];
			clearStoppedAnnotation(
				_chatId,
				$chatId,
				responseMessage.id,
				typeof document === 'undefined' ? null : document
			);
			clearStoppedResponseStatus(responseMessage);
			responseMessage.done = false;
			await tick();

			const model = $models
				.filter((m) => m.id === (responseMessage?.selectedModelId ?? responseMessage.model))
				.at(0);

			if (model) {
				await sendPromptSocket(history, model, responseMessage.id, _chatId);
			}
		}
	};

	const mergeResponses = async (messageId, responses, _chatId) => {
		console.log('mergeResponses', messageId, responses);
		const message = history.messages[messageId];
		const mergedResponse = {
			status: true,
			content: ''
		};
		message.merged = mergedResponse;
		history.messages[messageId] = message;

		try {
			const [res, controller] = await generateMoACompletion(
				localStorage.token,
				message.model,
				history.messages[message.parentId].content,
				responses
			);

			if (res && res.ok && res.body) {
				const textStream = await createOpenAITextStream(res.body, $settings.splitLargeChunks);
				for await (const update of textStream) {
					const { value, done, sources, error, usage } = update;
					if (error || done) {
						break;
					}

					if (mergedResponse.content == '' && value == '\n') {
						continue;
					} else {
						mergedResponse.content += value;
						history.messages[messageId] = message;
					}

					if (autoScroll) {
						scrollToBottom();
					}
				}

				await saveChatHandler(_chatId, history);
			} else {
				console.error(res);
			}
		} catch (e) {
			console.error(e);
		}
	};

	const initChatHandler = async (history) => {
		let _chatId = $chatId;

		if (!$temporaryChatEnabled) {
			chat = await createNewChat(localStorage.token, {
				id: _chatId,
				title: $i18n.t('New Chat'),
				models: selectedModels,
				system: $settings.system ?? undefined,
				params: params,
				history: history,
				messages: createMessagesList(history, history.currentId),
				tags: [],
				timestamp: Date.now()
			});

			_chatId = chat.id;
			await chatId.set(_chatId);

			await chats.set(await getChatList(localStorage.token, $currentChatPage));
			currentChatPage.set(1);

			window.history.replaceState(history.state, '', `/c/${_chatId}`);
		} else {
			if (!isEphemeralChatId(_chatId) || _chatId.length <= 6) {
				try {
					const connectedSocket = await waitForConnectedSocket(get(socket));
					await confirmConnectedSocketUser(connectedSocket, localStorage.token);
					_chatId = createTemporaryChatId(connectedSocket.id, uuidv4());
				} catch (_error) {
					_chatId = `local:${uuidv4()}`;
				}
			}
			await chatId.set(_chatId);
		}
		await tick();

		return _chatId;
	};

	const saveChatHandler = async (_chatId, history) => {
		if ($chatId == _chatId) {
			if (!$temporaryChatEnabled) {
				chat = await updateChatById(localStorage.token, _chatId, {
					models: selectedModels,
					history: history,
					messages: createMessagesList(history, history.currentId),
					params: params,
					files: chatFiles
				});
				currentChatPage.set(1);
				await chats.set(await getChatList(localStorage.token, $currentChatPage));
			}
		}
	};
</script>

<svelte:head>
	<title>
		{$chatTitle
			? `${$chatTitle.length > 30 ? `${$chatTitle.slice(0, 30)}...` : $chatTitle} | ${$WEBUI_NAME}`
			: `${$WEBUI_NAME}`}
	</title>
</svelte:head>

<audio id="audioElement" src="" style="display: none;" />

<EventConfirmDialog
	bind:show={showEventConfirmation}
	title={eventConfirmationTitle}
	message={eventConfirmationMessage}
	input={eventConfirmationInput}
	inputPlaceholder={eventConfirmationInputPlaceholder}
	inputValue={eventConfirmationInputValue}
	on:confirm={(e) => {
		if (e.detail) {
			eventCallback(e.detail);
		} else {
			eventCallback(true);
		}
	}}
	on:cancel={() => {
		eventCallback(false);
	}}
/>

<div
	class="h-screen max-h-[100dvh] transition-width duration-200 ease-in-out {$showSidebar
		? nativeCompatibility
			? '  md:max-w-[calc(100%-var(--sidebar-width))]'
			: '  md:max-w-[calc(100%-260px)]'
		: ' '} w-full max-w-full {nativeCompatibility ? 'min-w-0' : ''} flex flex-col"
	id="chat-container"
	role={nativeCompatibility ? 'presentation' : undefined}
	use:nativePaneShellContract={nativeCompatibility}
>
	{#if !loading}
		{#if $settings?.backgroundImageUrl ?? null}
			<div
				class="absolute {$showSidebar
					? 'md:max-w-[calc(100%-260px)] md:translate-x-[260px]'
					: ''} top-0 left-0 w-full h-full bg-cover bg-center bg-no-repeat"
				style="background-image: url({$settings.backgroundImageUrl})  "
			/>

			<div
				class="absolute top-0 left-0 w-full h-full bg-linear-to-t from-white to-white/85 dark:from-gray-900 dark:to-gray-900/90 z-0"
			/>
		{/if}

		<PaneGroup direction="horizontal" class={nativeCompatibility ? 'w-full h-full flex flex-col' : 'w-full h-full'}>
			<Pane defaultSize={50} class={nativeCompatibility
				? 'relative w-full h-full min-h-0 flex'
				: 'h-full flex relative max-w-full flex-col'}>
				<div
					data-main-chat-pane={nativeCompatibility ? '' : undefined}
					data-panel-group={nativeCompatibility && !$mobile ? 'default' : undefined}
					id={nativeCompatibility && !$mobile ? 'chat-panel-main-chat-view' : nativeCompatibility ? undefined : 'chat-pane'}
					role={nativeCompatibility && !$mobile ? 'tabpanel' : undefined}
					aria-labelledby={nativeCompatibility && !$mobile ? 'chat-panel-main-chat' : undefined}
					class={nativeCompatibility
					? 'h-full flex relative max-w-full min-w-0 min-h-0 flex-1 flex-col col-start-1 row-start-2'
					: 'flex h-full min-h-0 w-full min-w-0 flex-col'}
				>
				{#if nativeCompatibility}
					<button
						id="new-chat-button"
						class="hidden"
						aria-label={$i18n.t('New Chat')}
						on:click={initNewChat}
					></button>
				{/if}
				<Navbar
					bind:this={navbarElement}
					chat={{
						id: $chatId,
						chat: {
							title: $chatTitle,
							models: selectedModels,
							system: $settings.system ?? undefined,
							params: params,
							history: history,
							timestamp: Date.now()
						}
					}}
					{history}
					title={$chatTitle}
					bind:selectedModels
					showModelSelector={!history.currentId}
					shareEnabled={!!history.currentId}
					{initNewChat}
				/>

				{#if chat?.id === $chatId && chat?.meta?._oa_missing_attachments?.version === 1 && Array.isArray(chat.meta._oa_missing_attachments.filenames) && chat.meta._oa_missing_attachments.filenames.length > 0}
					<aside class="mx-3 mb-2 shrink-0 relative z-20 max-h-32 overflow-auto rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-sm text-amber-950 dark:border-amber-700 dark:bg-amber-950 dark:text-amber-100 {nativeCompatibility ? ($mobile ? 'mt-24' : 'mt-12') : 'mt-16'}" role="status" aria-label={$i18n.t('Missing attachments')}>
						<p>{$i18n.t('This conversation was recovered without the following missing attachments. Its original records are preserved in the migration archive.')}</p>
						<ul class="list-disc pl-5 break-all">
							{#each chat.meta._oa_missing_attachments.filenames as filename}
								{#if typeof filename === 'string'}<li>{filename}</li>{/if}
							{/each}
						</ul>
					</aside>
				{/if}

				<div
					id={nativeCompatibility ? 'chat-pane' : undefined}
					class={nativeCompatibility
					? 'flex flex-col flex-auto z-10 w-full @container overflow-auto'
					: 'flex flex-col flex-auto z-10 w-full @container'}
				>
					{#if $settings?.landingPageMode === 'chat' || createMessagesList(history, history.currentId).length > 0}
						{#if nativeCompatibility}
							<div class="sr-only" aria-live="polite" aria-atomic="true">
								{history.messages[history.currentId]?.done ? 'Response complete' : 'Response in progress'}
							</div>
						{/if}
						<div
							class=" pb-2.5 flex flex-col justify-between w-full flex-auto overflow-auto h-0 max-w-full z-10 scrollbar-hidden"
							id="messages-container"
							bind:this={messagesContainerElement}
							on:scroll={(e) => {
								autoScroll =
									messagesContainerElement.scrollHeight - messagesContainerElement.scrollTop <=
									messagesContainerElement.clientHeight + 5;
							}}
						>
							<div class=" h-full w-full flex flex-col">
								<Messages
									chatId={$chatId}
									bind:history
									bind:autoScroll
									bind:prompt
									{selectedModels}
									{atSelectedModel}
									{sendPrompt}
									{showMessage}
									{submitMessage}
									{continueResponse}
									{regenerateResponse}
									{mergeResponses}
									{chatActionHandler}
									{addMessages}
									bottomPadding={files.length > 0}
								/>
							</div>
						</div>

						<div class={nativeCompatibility ? 'pb-2 z-10' : 'pb-[1rem]'}>
							<MessageInput
								chatId={$chatId}
								suppressInitialFocus={nativeCompatibility && Boolean(chatIdProp)}
								{history}
								{taskIds}
								bind:selectedModels
								bind:files
								bind:prompt
								bind:autoScroll
								bind:selectedToolIds
								bind:imageGenerationEnabled
								bind:codeInterpreterEnabled
								bind:webSearchEnabled
								bind:atSelectedModel
								toolServers={$toolServers}
								transparentBackground={$settings?.backgroundImageUrl ?? false}
								{stopResponse}
								{createMessagePair}
								onChange={(input) => {
									if (draftReady) {
										saveChatDraft(localStorage, draftContext($chatId), input);
									}
								}}
								on:upload={async (e) => {
									const { type, data } = e.detail;

									if (type === 'web') {
										await uploadWeb(data);
									} else if (type === 'youtube') {
										await uploadYoutubeTranscription(data);
									} else if (type === 'google-drive') {
										await uploadGoogleDriveFile(data);
									}
								}}
								on:submit={async (e) => {
									if (e.detail || files.length > 0) {
										await tick();
										submitPrompt(
											($settings?.richTextInput ?? true)
												? e.detail.replaceAll('\n\n', '\n')
												: e.detail
										);
									}
								}}
							/>

							<div
								class="absolute bottom-1 text-xs text-gray-500 text-center line-clamp-1 right-0 left-0"
							>
								<!-- {$i18n.t('LLMs can make mistakes. Verify important information.')} -->
							</div>
						</div>
					{:else}
						{#if nativeCompatibility}<div class="sr-only" aria-live="polite" aria-atomic="true"></div>{/if}
						<div class={nativeCompatibility ? 'flex items-center h-full' : 'overflow-auto w-full h-full flex items-center'}>
							<Placeholder
								{history}
								bind:selectedModels
								bind:files
								bind:prompt
								bind:autoScroll
								bind:selectedToolIds
								bind:imageGenerationEnabled
								bind:codeInterpreterEnabled
								bind:webSearchEnabled
								bind:atSelectedModel
								transparentBackground={$settings?.backgroundImageUrl ?? false}
								toolServers={$toolServers}
								{stopResponse}
								{createMessagePair}
								onChange={(input) => {
									if (draftReady) {
										saveChatDraft(localStorage, draftContext($chatId), input);
									}
								}}
								on:upload={async (e) => {
									const { type, data } = e.detail;

									if (type === 'web') {
										await uploadWeb(data);
									} else if (type === 'youtube') {
										await uploadYoutubeTranscription(data);
									}
								}}
								on:submit={async (e) => {
									if (e.detail || files.length > 0) {
										await tick();
										submitPrompt(
											($settings?.richTextInput ?? true)
												? e.detail.replaceAll('\n\n', '\n')
												: e.detail
										);
									}
								}}
							/>
						</div>
					{/if}
				</div>
			</div>

			<ChatControls
				bind:this={controlPaneComponent}
				title={$chatTitle || $i18n.t('New Chat')}
				{chat}
				bind:history
				bind:chatFiles
				bind:params
				bind:files
				bind:pane={controlPane}
				chatId={$chatId}
				modelId={selectedModelIds?.at(0) ?? null}
				models={selectedModelIds.reduce((a, e, i, arr) => {
					const model = $models.find((m) => m.id === e);
					if (model) {
						return [...a, model];
					}
					return a;
				}, [])}
				{submitPrompt}
				{stopResponse}
				{showMessage}
				{eventTarget}
			/>
			</Pane>
		</PaneGroup>
	{:else if loading}
		<div class=" flex items-center justify-center h-full w-full">
			<div class="m-auto">
				<Spinner />
			</div>
		</div>
	{/if}
</div>

{#if nativeSelectionToolbarMounted}
	<CurrentSelectionToolbar
		chatId={$chatId}
		messageId={history.currentId}
		on:prompt={async (event) => {
			prompt = `${event.detail.action}: ${event.detail.text}`;
			await tick();
			document.getElementById('chat-input')?.focus();
		}}
	/>
{/if}
