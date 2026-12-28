//
//  MessagingView.swift
//  Columba-iOS
//
//  Main chat view with message list, navigation bar, and input bar.
//  Matches Android Columba design with glass material styling.
//

import SwiftUI
import RNSAPI
import PhotosUI
import UniformTypeIdentifiers
import os.log
#if canImport(UIKit)
import UIKit
import QuickLook
#endif
#if canImport(AppKit)
import AppKit
#endif

private let logger = Logger(subsystem: "network.columba.Columba", category: "MessagingView")

/// Stable presentation value for a message body that can be selected and copied.
/// Whitespace-only bodies have no useful substring and do not expose the action.
struct MessageTextSelection: Identifiable, Equatable {
    let id: String
    let text: String

    init?(message: Message) {
        guard !message.content.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return nil
        }
        id = message.id
        text = message.content
    }
}

#if os(iOS)
/// Native read-only text control so iOS owns selection handles and the copy menu.
struct SelectableMessageTextView: UIViewRepresentable {
    let text: String

    static func makeTextView(text: String) -> UITextView {
        let textView = UITextView()
        textView.text = text
        textView.isEditable = false
        textView.isSelectable = true
        textView.isScrollEnabled = true
        textView.backgroundColor = .clear
        textView.font = .preferredFont(forTextStyle: .body)
        textView.adjustsFontForContentSizeCategory = true
        textView.textContainerInset = UIEdgeInsets(top: 12, left: 12, bottom: 12, right: 12)
        textView.accessibilityIdentifier = "selectable_message_text"
        return textView
    }

    func makeUIView(context: Context) -> UITextView {
        Self.makeTextView(text: text)
    }

    func updateUIView(_ textView: UITextView, context: Context) {
        guard textView.text != text else { return }
        textView.text = text
    }
}
#endif

struct SelectableMessageTextSheet: View {
    let selection: MessageTextSelection
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            #if os(iOS)
            SelectableMessageTextView(text: selection.text)
                .navigationTitle(String(localized: "Select Text"))
                .navigationBarTitleDisplayMode(.inline)
            #else
            ScrollView {
                Text(selection.text)
                    .textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding()
            }
            .navigationTitle(String(localized: "Select Text"))
            #endif
        }
        .toolbar {
            ToolbarItem(placement: .confirmationAction) {
                Button(String(localized: "Done")) { dismiss() }
            }
        }
    }
}

@MainActor
enum MessagingDraftBootstrap {
    enum Outcome {
        case restored(String)
        case restoreFailed
    }

    static func prepare(
        loadMessages: () async -> Void,
        restoreDraft: () async throws -> String?
    ) async throws -> Outcome {
        await loadMessages()
        try Task.checkCancellation()

        let outcome: Outcome
        do {
            outcome = .restored(try await restoreDraft() ?? "")
        } catch let error as CancellationError {
            throw error
        } catch {
            logger.error("Draft restore failed; persistence remains gated")
            outcome = .restoreFailed
        }

        try Task.checkCancellation()
        return outcome
    }

    static func commit(
        _ outcome: Outcome,
        applyRestoredText: (String) -> Void,
        handleRestoreFailure: () -> Void,
        publishConversation: () -> Void
    ) throws {
        try Task.checkCancellation()

        switch outcome {
        case .restored(let restoredText):
            applyRestoredText(restoredText)
        case .restoreFailed:
            handleRestoreFailure()
        }

        publishConversation()
    }
}

/// Production boundary between SwiftUI composer lifecycle events and draft persistence.
/// Persistence remains gated after a failed restore so an empty lifecycle event cannot
/// destroy durable text that the screen was unable to read. The first explicit user edit
/// deliberately supersedes that unknown durable value and opens the gate.
@MainActor
final class MessagingComposerLifecycle {
    private let autosave: any DraftAutosaving
    private(set) var draftPersistenceReady = false

    init(autosave: any DraftAutosaving) {
        self.autosave = autosave
    }

    func restore() async throws -> String? {
        try await autosave.restore()
    }

    func applyProgrammaticRestore(_ text: String, applyText: (String) -> Void) {
        applyText(text)
        draftPersistenceReady = true
    }

    func restoreFailed() {
        draftPersistenceReady = false
    }

    func userEdited(_ text: String, applyText: (String) -> Void) {
        applyText(text)
        draftPersistenceReady = true
        autosave.textChanged(text)
    }

    func clearForSend(applyText: () -> Void) {
        if draftPersistenceReady {
            autosave.clearImmediately()
        }
        applyText()
    }

    func navigationFlush(_ text: String) async {
        guard draftPersistenceReady else { return }
        await autosave.flush(text)
    }

    func backgroundFlush(_ text: String) async {
        guard draftPersistenceReady else { return }
        await autosave.flush(text)
    }
}

/// Main messaging/chat screen view.
///
/// Layout:
/// - Navigation bar: back, peer name with status, action icons
/// - ScrollView with message bubbles (fills screen)
/// - MessageInputBar as a safeAreaInset at the bottom
///
/// The safeAreaInset pattern is the SwiftUI-canonical approach for messaging views:
/// it extends the scroll view's bottom safe area by the input bar height, so iOS
/// automatically moves the input bar above the keyboard and the scroll view's
/// visible area is correctly sized — no manual keyboard height tracking needed.
@available(iOS 17.0, macOS 14.0, *)
struct MessagingView: View {
    // MARK: - Dependencies

    let conversation: Conversation
    let appServices: AppServices
    let messageRepository: MessageRepository
    private let settingsRepository = SettingsRepository()

    // MARK: - State

    @State private var viewModel: MessagingViewModel?
    @State private var composerLifecycle: MessagingComposerLifecycle?
    @State private var messageText = ""
    @State private var showPhotoPicker = false
    @State private var showFilePicker = false
    @State private var selectedPhotoItem: PhotosPickerItem?
    @State private var attachedImage: UIImage?
    @State private var attachedFiles: [RnsFileAttachment] = []
    @State private var showQualityPicker = false
    @State private var pendingRawImage: UIImage?
    @State private var selectedImagePreset: SettingsViewModel.ImageQualityPreset = .high
    // MARK: - Voice message state (issue #168)
    /// Shared player for the timeline's field-7 audio bubbles (one per
    /// conversation screen, so a single voice message plays at a time).
    @State private var voicePlayer = VoiceMessagePlayer()
    /// The composer's recorder (in-memory; a recording is a temp file until
    /// sent, then the payload is in the message's field-7 attachment).
    @State private var voiceRecorder = VoiceMessageRecorder()
    /// The finalized, unsent voice recording (kept alongside the recorder so
    /// `sendMessage` can capture it before the recorder is reset).
    @State private var pendingVoice: AudioAttachment?
    /// True while the voice quality picker is presented.
    @State private var showVoiceQualityPicker = false
    /// The profile selected in the voice quality picker (default = Medium).
    @State private var selectedVoiceFormat: VoiceMessageFormat = .defaultFormat
    /// True while the composer voice panel (VoiceDraftRow) is open: from the
    /// quality picker's confirm until the recording is sent, removed, or the
    /// panel is closed (mirrors Android's `showVoiceControls`).
    @State private var voicePanelOpen = false
    @State private var isNearBottom = true
    /// One-shot flag so the post-load scroll-to-bottom only fires the
    /// first time messages populate. Subsequent message arrivals use
    /// `onChange(of: messages.last?.id)` and only scroll when already
    /// near the bottom.
    @State private var didInitialScroll = false
    @State private var detailMessage: Message?
    @State private var deleteConfirmMessage: Message?
    @State private var showLocationConfirm = false
    @State private var showCodecSheet = false
    @State private var emojiPickerTargetMessage: Message?
    @State private var reactionModeMessage: Message?
    @State private var textSelection: MessageTextSelection?
    @State private var isSavedContact: Bool = false
    /// Set when a voice call can't be placed (no telephony path to the peer)
    /// so the user gets feedback instead of the codec sheet silently dismissing.
    @State private var callUnavailableMessage: String?
    @State private var showTextSizePicker = false
    @State private var messageTextScale = SettingsRepository.MessageTextScale.defaultValue
    @State private var nomadNetLinkTarget: MessageLinkTarget?
    @StateObject private var attachmentPreviewStore = MessageAttachmentPreviewStore()
    @State private var attachmentPreviewError: String?
    @State private var attachmentImportError: String?
    @Environment(\.dismiss) private var dismiss
    @Environment(\.openURL) private var openURL
    @Environment(\.scenePhase) private var scenePhase

    // MARK: - Body

    var body: some View {
        Group {
            if let vm = viewModel {
                #if os(iOS)
                MessageTimelineView(
                    conversationID: conversation.id,
                    messages: vm.messages,
                    messageTextScale: messageTextScale,
                    isLoadingMore: vm.isLoadingMore,
                    allMessagesLoaded: vm.allMessagesLoaded,
                    reactionModeMessageID: reactionModeMessage?.id,
                    onLoadOlder: {
                        await vm.loadMoreMessages()
                    },
                    onReply: { message in
                        guard message.messageHash != nil,
                              vm.canTargetMessage(messageId: message.id) else { return }
                        withAnimation(.easeInOut(duration: 0.25)) {
                            vm.replyToMessage = message
                        }
                    },
                    onToggleReaction: { message, emoji in
                        guard vm.canTargetMessage(messageId: message.id) else { return }
                        Task {
                            await vm.sendReaction(
                                targetMessageId: message.id,
                                targetMessageHash: message.messageHash,
                                emoji: emoji
                            )
                        }
                    },
                    onLongPress: { message in
                        attachmentPreviewStore.beginReactionMode()
                        withAnimation(.easeInOut(duration: 0.2)) {
                            reactionModeMessage = message
                        }
                    },
                    onShowDeliveryFailure: { message in
                        detailMessage = message
                    },
                    onOpenLink: openMessageLink,
                    onOpenImage: openImageAttachment,
                    onOpenFileAttachment: openFileAttachment,
                    voicePlayer: voicePlayer
                )
                .safeAreaInset(edge: .bottom, spacing: 0) {
                    MessageInputBar(
                        text: messageTextBinding,
                        attachedImage: $attachedImage,
                        attachedFiles: $attachedFiles,
                        replyToMessage: vm.replyToMessage,
                        onDismissReply: { withAnimation(.easeInOut(duration: 0.25)) { vm.replyToMessage = nil } },
                        onSend: sendMessage,
                        onImagePicker: { showPhotoPicker = true },
                        onAttachment: { showFilePicker = true },
                        onAttachmentRemove: { attachment in
                            if let fileURL = attachment.fileURL {
                                AppGroupPaths.releaseOutboundDraft(fileURL)
                            }
                        },
                        onVoiceRecord: { showVoiceQualityPicker = true },
                        voiceRecorder: voicePanelOpen ? voiceRecorder : nil,
                        voicePlayer: voicePlayer,
                        onVoiceStartRecording: { format in startVoiceRecording(format: format) },
                        onVoiceRemoveDraft: { voiceRecorder.removeSelected(); voicePanelOpen = false },
                        onVoiceClosePanel: { voiceRecorder.cancel(); voicePanelOpen = false }
                    )
                    .photosPicker(isPresented: $showPhotoPicker, selection: $selectedPhotoItem, matching: .images)
                    .onChange(of: selectedPhotoItem) { _, newItem in
                        guard let newItem else { return }
                        Task {
                            do {
                                if let data = try await newItem.loadTransferable(type: Data.self),
                                   let image = UIImage(data: data) {
                                    await MainActor.run {
                                        pendingRawImage = image
                                        selectedImagePreset = UserDefaults.standard.string(forKey: "image_quality_preset")
                                            .flatMap { SettingsViewModel.ImageQualityPreset(rawValue: $0) } ?? .high
                                        showQualityPicker = true
                                    }
                                }
                            } catch {
                                logger.error("Failed to load image: \(error)")
                            }
                            await MainActor.run {
                                selectedPhotoItem = nil
                            }
                        }
                    }
                    .fileImporter(
                        isPresented: $showFilePicker,
                        allowedContentTypes: [.data],
                        allowsMultipleSelection: true
                    ) { result in
                        if case .success(let urls) = result {
                            stageImportedFiles(urls)
                        }
                    }
                }
                #else
                ScrollViewReader { proxy in
                    ScrollView {
                        LazyVStack(spacing: 12) {
                            // Load-more trigger at top
                            if !vm.allMessagesLoaded {
                                ProgressView()
                                    .frame(maxWidth: .infinity)
                                    .padding(.vertical, 8)
                                    .onAppear {
                                        Task {
                                            await vm.loadMoreMessages()
                                        }
                                    }
                            }

                            ForEach(vm.messages) { message in
                                SwipeToReplyContainer(onReply: {
                                    guard message.messageHash != nil,
                                          vm.canTargetMessage(messageId: message.id) else { return }
                                    withAnimation(.easeInOut(duration: 0.25)) {
                                        vm.replyToMessage = message
                                    }
                                }) {
                                    MessageBubble(
                                        message: message,
                                        messageTextScale: messageTextScale,
                                        onToggleReaction: { emoji in
                                            Task {
                                                await vm.sendReaction(
                                                    targetMessageId: message.id,
                                                    targetMessageHash: message.messageHash,
                                                    emoji: emoji
                                                )
                                            }
                                        },
                                        onTapReplyPreview: { replyId in
                                            DispatchQueue.main.async {
                                                guard reactionModeMessage?.id != message.id else { return }
                                                withAnimation {
                                                    proxy.scrollTo(replyId, anchor: .center)
                                                }
                                            }
                                        },
                                        onLongPress: {
                                            attachmentPreviewStore.beginReactionMode()
                                            withAnimation(.easeInOut(duration: 0.2)) {
                                                reactionModeMessage = message
                                            }
                                        },
                                        onOpenLink: { target in
                                            DispatchQueue.main.async {
                                                guard reactionModeMessage?.id != message.id else { return }
                                                openMessageLink(target)
                                            }
                                        },
                                        onOpenImage: { openImageAttachment(message) },
                                        onOpenFileAttachment: { index in
                                            openFileAttachment(message, index: index)
                                        },
                                        voicePlayer: voicePlayer
                                    )
                                }
                                .id(message.id)
                                .transition(.asymmetric(
                                    insertion: .move(edge: .bottom).combined(with: .opacity),
                                    removal: .opacity
                                ))
                            }

                            // Invisible anchor at bottom: tracks scroll position
                            // AND drives the one-shot initial scroll. `onAppear`
                            // fires only once SwiftUI has actually realized this
                            // 1px row in the layout — which is the exact signal
                            // the previous `.task` + 50 ms sleep was guessing
                            // at, but without the arbitrary delay or the
                            // cancellation race that came with it. If
                            // `.defaultScrollAnchor(.bottom)` lands the
                            // viewport correctly, this row is realized
                            // immediately and the scroll is a no-op; if the
                            // anchor lands inside unrealized space, the
                            // explicit `scrollTo` here forces the LazyVStack
                            // to lay out the bottom and the user sees the
                            // latest message.
                            Color.clear
                                .frame(height: 1)
                                .id("bottom-anchor")
                                .onAppear {
                                    isNearBottom = true
                                    if !didInitialScroll {
                                        proxy.scrollTo("bottom-anchor", anchor: .bottom)
                                        didInitialScroll = true
                                    }
                                }
                                .onDisappear { isNearBottom = false }
                        }
                        .padding(.horizontal, 16)
                        .padding(.vertical, 12)
                    }
                    // Input bar as a safe area inset: iOS automatically moves it above
                    // the keyboard and adjusts the scroll view's visible area to match.
                    .safeAreaInset(edge: .bottom, spacing: 0) {
                        MessageInputBar(
                            text: messageTextBinding,
                            attachedImage: $attachedImage,
                            attachedFiles: $attachedFiles,
                            replyToMessage: vm.replyToMessage,
                            onDismissReply: { withAnimation(.easeInOut(duration: 0.25)) { vm.replyToMessage = nil } },
                            onSend: sendMessage,
                            onImagePicker: { showPhotoPicker = true },
                            onAttachment: { showFilePicker = true },
                            onAttachmentRemove: { attachment in
                                if let fileURL = attachment.fileURL {
                                    AppGroupPaths.releaseOutboundDraft(fileURL)
                                }
                            },
                            onVoiceRecord: { showVoiceQualityPicker = true },
                            voiceRecorder: voicePanelOpen ? voiceRecorder : nil,
                            voicePlayer: voicePlayer,
                            onVoiceStartRecording: { format in startVoiceRecording(format: format) },
                            onVoiceRemoveDraft: { voiceRecorder.removeSelected(); voicePanelOpen = false },
                            onVoiceClosePanel: { voiceRecorder.cancel(); voicePanelOpen = false }
                        )
                        .photosPicker(isPresented: $showPhotoPicker, selection: $selectedPhotoItem, matching: .images)
                        .onChange(of: selectedPhotoItem) { _, newItem in
                            guard let newItem else { return }
                            Task {
                                do {
                                    if let data = try await newItem.loadTransferable(type: Data.self) {
                                        if let image = UIImage(data: data) {
                                            await MainActor.run {
                                                // Store raw image and show quality picker
                                                pendingRawImage = image
                                                selectedImagePreset = UserDefaults.standard.string(forKey: "image_quality_preset")
                                                    .flatMap { SettingsViewModel.ImageQualityPreset(rawValue: $0) } ?? .high
                                                showQualityPicker = true
                                            }
                                        }
                                    }
                                } catch {
                                    logger.error("Failed to load image: \(error)")
                                }
                                await MainActor.run {
                                    selectedPhotoItem = nil
                                }
                            }
                        }
                        .fileImporter(
                            isPresented: $showFilePicker,
                            allowedContentTypes: [.data],
                            allowsMultipleSelection: true
                        ) { result in
                            if case .success(let urls) = result {
                                stageImportedFiles(urls)
                            }
                        }
                    }
                    .defaultScrollAnchor(.bottom)
                    .scrollDismissesKeyboard(.interactively)
                    .onTapGesture {
                        #if canImport(UIKit)
                        UIApplication.shared.sendAction(
                            #selector(UIResponder.resignFirstResponder),
                            to: nil, from: nil, for: nil
                        )
                        #endif
                    }
                    // First-render anchor is now driven from the
                    // bottom-anchor's `onAppear` (see the LazyVStack
                    // above). That fires exactly when SwiftUI has
                    // realized the 1px row, eliminating both the
                    // arbitrary 50 ms timing window and the
                    // task-cancellation race that the prior
                    // `.task(id:)` approach needed.
                    // Scroll to bottom when a new message arrives (if already near bottom)
                    .onChange(of: vm.messages.last?.id) { _, _ in
                        if isNearBottom {
                            scrollToBottom(proxy: proxy)
                        }
                    }
                    // Scroll to bottom when the keyboard appears so the latest message
                    // stays visible above the keyboard.
                    #if canImport(UIKit)
                    .task {
                        for await _ in NotificationCenter.default.notifications(
                            named: UIResponder.keyboardWillShowNotification
                        ) {
                            guard isNearBottom else { continue }
                            // Brief delay lets the keyboard animation begin before we scroll,
                            // so the scroll lands in the right position.
                            try? await Task.sleep(for: .milliseconds(100))
                            scrollToBottom(proxy: proxy)
                        }
                    }
                    #endif
                }
                #endif
            } else {
                ProgressView()
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .background(Theme.backgroundPrimary)
        .overlay {
            if let msg = reactionModeMessage {
                ReactionOverlay(
                    message: msg,
                    onReact: { emoji in
                        Task {
                            await viewModel?.sendReaction(
                                targetMessageId: msg.id,
                                targetMessageHash: msg.messageHash,
                                emoji: emoji
                            )
                        }
                    },
                    onReply: {
                        guard msg.messageHash != nil,
                              viewModel?.canTargetMessage(messageId: msg.id) == true else { return }
                        withAnimation(.easeInOut(duration: 0.25)) {
                            viewModel?.replyToMessage = msg
                        }
                    },
                    onCopy: {
                        #if os(iOS)
                        UIPasteboard.general.string = msg.content
                        #else
                        NSPasteboard.general.clearContents()
                        NSPasteboard.general.setString(msg.content, forType: .string)
                        #endif
                    },
                    onSelectText: MessageTextSelection(message: msg).map { selection in
                        { textSelection = selection }
                    },
                    onDetails: {
                        detailMessage = msg
                    },
                    onDelete: viewModel?.canDeleteMessage(messageId: msg.id) == true ? {
                        deleteConfirmMessage = msg
                    } : nil,
                    canTarget: viewModel?.canTargetMessage(messageId: msg.id) == true,
                    onRetry: msg.deliveryStatus == .failed ? {
                        Task { await viewModel?.retryMessage(messageId: msg.id) }
                    } : nil,
                    onMoreEmoji: {
                        emojiPickerTargetMessage = msg
                    },
                    onDismiss: {
                        attachmentPreviewStore.endReactionMode()
                        withAnimation(.easeInOut(duration: 0.2)) {
                            reactionModeMessage = nil
                        }
                    }
                )
            }
        }
        #if os(iOS)
        .navigationBarBackButtonHidden(true)
        .navigationBarTitleDisplayMode(.inline)
        .background(InteractivePopGestureEnabler())
        .toolbar {
            ToolbarItem(placement: .navigationBarLeading) {
                leadingToolbar
            }
            ToolbarItem(placement: .principal) {
                titleView
            }
            ToolbarItem(placement: .navigationBarTrailing) {
                trailingToolbar
            }
        }
        .toolbarBackground(.ultraThinMaterial, for: .navigationBar)
        .toolbarBackground(.visible, for: .navigationBar)
        #else
        .toolbar {
            ToolbarItem(placement: .navigation) {
                leadingToolbar
            }
            ToolbarItem(placement: .principal) {
                titleView
            }
        }
        #endif
        .navigationDestination(item: $nomadNetLinkTarget) { target in
            nomadNetDestination(for: target)
        }
        .sheet(isPresented: $showQualityPicker) {
            // Presented via a computed property (not inlined in the body):
            // this body sits at the edge of the Swift type-checker's
            // expression-complexity budget, and inlining the sheet's view +
            // closures makes it fail with "unable to type-check in
            // reasonable time". Kept out of the body for that reason.
            imageQualityPickerSheet
        }
        // Voice message quality picker (issue #168). Confirm starts recording
        // with the chosen profile; the recorder's draft row then shows above
        // the composer.
        .sheet(isPresented: $showVoiceQualityPicker) {
            voiceQualityPickerSheet
        }
        // Keep `pendingVoice` in sync with the recorder's finalized draft so
        // `sendMessage` can capture it (and clear it) without re-reading the
        // recorder's observable state mid-send. Returning to `.idle` (cancel,
        // remove, teardown) also closes the panel, mirroring Android's
        // `showVoiceControls = false` on every cancel/close path.
        .onChange(of: voiceRecorder.state) { _, newState in
            if case .completed(let recording) = newState {
                pendingVoice = recording.audio
            } else if case .idle = newState {
                pendingVoice = nil
                voicePanelOpen = false
            }
        }
        // Codec picker → place the voice call. The active/outgoing call UI
        // (VoiceCallScreen) is presented app-root in MainTabView off
        // callManager.callState, so it survives navigating away from the chat.
        .sheet(isPresented: $showCodecSheet) {
            CodecSelectionSheet { profile in
                showCodecSheet = false
                #if os(iOS)
                let dest = conversation.destinationHash
                let name = conversation.peerName
                Task { @MainActor in
                    guard let cm = appServices.callManager else { return }
                    // CallManager resolves this delivery announce to the cached
                    // sibling telephony announce when available, otherwise it
                    // derives <identity>.lxst.telephony. The backend receives
                    // only that telephony hash and actively requests its path.
                    cm.initiateCall(destinationHash: dest, profile: profile, peerDisplayName: name)
                }
                #endif
            }
            .presentationDetents([.medium])
            .presentationDragIndicator(.visible)
        }
        .sheet(item: $detailMessage) { message in
            let currentMessage = viewModel?.currentMessage(for: message) ?? message
            MessageDetailView(message: currentMessage)
        }
        .sheet(item: $textSelection) { selection in
            SelectableMessageTextSheet(selection: selection)
                .presentationDetents([.medium, .large])
                .presentationDragIndicator(.visible)
        }
        .alert("Delete Message?", isPresented: Binding(
            get: { deleteConfirmMessage != nil },
            set: { if !$0 { deleteConfirmMessage = nil } }
        )) {
            Button("Cancel", role: .cancel) {
                deleteConfirmMessage = nil
            }
            Button("Delete", role: .destructive) {
                if let msg = deleteConfirmMessage {
                    Task {
                        await viewModel?.deleteMessage(messageId: msg.id, messageHash: msg.messageHash)
                    }
                    deleteConfirmMessage = nil
                }
            }
        } message: {
            Text("This message will be permanently deleted from this device.")
        }
        .alert("Call Unavailable", isPresented: Binding(
            get: { callUnavailableMessage != nil },
            set: { if !$0 { callUnavailableMessage = nil } }
        )) {
            Button("OK", role: .cancel) { callUnavailableMessage = nil }
        } message: {
            Text(callUnavailableMessage ?? "")
        }
        #if os(iOS)
        .sheet(isPresented: $showLocationConfirm) {
            LocationShareSheet(onStart: { duration in
                appServices.locationSharingManager?.startSharing(
                    with: conversation.destinationHash,
                    duration: duration
                )
            })
            .presentationDetents([.medium])
        }
        #endif
        .sheet(item: $emojiPickerTargetMessage) { target in
            EmojiPickerSheet { emoji in
                Task {
                    await viewModel?.sendReaction(
                        targetMessageId: target.id,
                        targetMessageHash: target.messageHash,
                        emoji: emoji
                    )
                }
            }
            .presentationDetents([.height(340)])
            .presentationDragIndicator(.visible)
        }
        .sheet(isPresented: $showTextSizePicker) {
            TextSizePickerSheet(currentScale: messageTextScale) { selectedScale in
                Task {
                    await settingsRepository.setMessageTextScale(selectedScale)
                    messageTextScale = await settingsRepository.getMessageTextScale()
                }
            }
            .presentationDetents([.height(460), .large])
            .presentationDragIndicator(.visible)
        }
        #if os(iOS)
        .quickLookPreview(attachmentPreviewURLBinding)
        .alert("Unable to Open Attachment", isPresented: Binding(
            get: { attachmentPreviewError != nil },
            set: { if !$0 { attachmentPreviewError = nil } }
        )) {
            Button("OK", role: .cancel) { attachmentPreviewError = nil }
        } message: {
            Text(attachmentPreviewError ?? "")
        }
        #endif
        .alert("Unable to Attach File", isPresented: Binding(
            get: { attachmentImportError != nil },
            set: { if !$0 { attachmentImportError = nil } }
        )) {
            Button("OK", role: .cancel) { attachmentImportError = nil }
        } message: {
            Text(attachmentImportError ?? "")
        }
        .onAppear {
            for attachment in attachedFiles {
                if let fileURL = attachment.fileURL {
                    AppGroupPaths.retainOutboundDraft(fileURL)
                }
            }
        }
        .onDisappear {
            flushDraft(for: .navigation)
            for attachment in attachedFiles {
                if let fileURL = attachment.fileURL {
                    AppGroupPaths.releaseOutboundDraft(fileURL)
                }
            }
            NotificationService.activeConversationThreadId = nil
            exitAttachmentInteractionState()
            // Stop playback and release the audio session we may have taken
            // for it: the view's player is per-conversation, so leaving while
            // a voice message plays would otherwise strand the shared
            // AVAudioSession active (other apps' interrupted audio couldn't
            // resume). stopCurrent is a no-op when nothing is playing.
            voicePlayer.stopCurrent()
        }
        .onChange(of: scenePhase) { oldPhase, newPhase in
            guard oldPhase == .active, newPhase != .active else { return }
            flushDraft(for: .background)
        }
        .task {
            messageTextScale = await settingsRepository.getMessageTextScale()
            let threadId = conversation.destinationHash.map { String(format: "%02x", $0) }.joined()
            NotificationService.activeConversationThreadId = threadId
            if let record = try? await messageRepository.fetchConversation(conversation.destinationHash) {
                isSavedContact = record.isFavorite != 0
            } else {
                isSavedContact = conversation.isFavorite
            }
            if viewModel == nil {
                // Load messages before setting viewModel so the ScrollView first
                // appears with content already populated. This lets .defaultScrollAnchor(.bottom)
                // work correctly — if viewModel were set first, the ScrollView would
                // appear with an empty LazyVStack, anchor to the bottom of nothing,
                // then messages would populate from the top.
                let vm = MessagingViewModel(
                    conversationHash: conversation.destinationHash,
                    repository: messageRepository,
                    appServices: appServices,
                    displayName: conversation.displayName
                )
                let controller = DraftAutosaveController(
                    repository: messageRepository,
                    conversationHash: conversation.destinationHash
                )
                let lifecycle = MessagingComposerLifecycle(autosave: controller)
                do {
                    let outcome = try await MessagingDraftBootstrap.prepare(
                        loadMessages: {
                            await vm.loadMessages()
                        },
                        restoreDraft: {
                            try await lifecycle.restore()
                        }
                    )
                    try MessagingDraftBootstrap.commit(
                        outcome,
                        applyRestoredText: { restoredText in
                            lifecycle.applyProgrammaticRestore(restoredText) {
                                messageText = $0
                            }
                            composerLifecycle = lifecycle
                        },
                        handleRestoreFailure: {
                            lifecycle.restoreFailed()
                            composerLifecycle = lifecycle
                        },
                        publishConversation: {
                            // Publish last so the composer is interactive only after restore.
                            viewModel = vm
                        }
                    )
                } catch is CancellationError {
                    // A later appearance retries bootstrap because no state was published.
                } catch {
                    logger.error("Messaging bootstrap failed")
                }
            } else {
                await viewModel?.loadMessages()
            }
        }
    }

    // MARK: - Toolbar Views

    private var leadingToolbar: some View {
        Button(action: { dismiss() }) {
            Image(systemName: "chevron.left")
                .font(.system(size: 17, weight: .semibold))
                .foregroundStyle(Theme.textPrimary)
        }
    }

    private var titleView: some View {
        HStack(spacing: 8) {
            Text(conversation.peerName)
                .font(.headline)
                .foregroundStyle(Theme.textPrimary)

            Circle()
                .fill(appServices.isConnected ? Color.green : Color.gray)
                .frame(width: 8, height: 8)
        }
    }

    // Base height of the image-quality bottom sheet, scaled by the user's
    // Dynamic Type size. @ScaledMetric grows the detent in lockstep with the
    // (larger) text so the sheet makes room for it instead of clipping its
    // content - the reported issue #181 had the header pushed off the top and
    // the Cancel/Attach buttons off the bottom at large accessibility text.
    @ScaledMetric(relativeTo: .body) private var imageQualitySheetHeight: CGFloat = 340

    // Image-quality bottom sheet. Kept as a standalone computed property so
    // its view + closures stay out of `body` (which is at the type-checker's
    // expression-complexity limit). Sizing: the detent height is a
    // @ScaledMetric that grows with Dynamic Type, and the content is pinned
    // to exactly that height (`.frame(height:)`): the header and the
    // Cancel/Attach buttons stay pinned while the quality options scroll in
    // between. Without the fixed frame the sheet proposes unbounded height to
    // the content and clips both ends instead of letting the ScrollView take
    // effect (issue #181: header off the top, buttons off the bottom at
    // large accessibility text).
    private var imageQualityPickerSheet: some View {
        ImageQualityPickerSheet(
            sheetHeight: imageQualitySheetHeight,
            selectedPreset: $selectedImagePreset,
            onConfirm: {
                if let raw = pendingRawImage {
                    attachedImage = raw.resizedToFit(maxDimension: selectedImagePreset.maxDimension)
                    // Remember choice for next time
                    UserDefaults.standard.set(selectedImagePreset.rawValue, forKey: "image_quality_preset")
                }
                pendingRawImage = nil
                showQualityPicker = false
            },
            onCancel: {
                pendingRawImage = nil
                showQualityPicker = false
            }
        )
        .presentationDetents([.height(imageQualitySheetHeight)])
        .presentationDragIndicator(.visible)
    }

    // Voice-quality bottom sheet height, scaled by Dynamic Type (same pattern
    // as the image-quality sheet, issue #181).
    @ScaledMetric(relativeTo: .body) private var voiceQualitySheetHeight: CGFloat = 360

    // Voice-quality bottom sheet (issue #168). Confirm closes the picker and
    // starts the recorder with the chosen profile; the recorder's draft row
    // then appears above the composer. Start failures surface in the recorder
    // state (the draft row shows the error).
    private var voiceQualityPickerSheet: some View {
        VoiceQualityPickerSheet(
            sheetHeight: voiceQualitySheetHeight,
            selectedFormat: $selectedVoiceFormat,
            onConfirm: { format in
                showVoiceQualityPicker = false
                openVoicePanel(format: format)
            },
            onCancel: {
                showVoiceQualityPicker = false
            }
        )
        .presentationDetents([.height(voiceQualitySheetHeight)])
        .presentationDragIndicator(.visible)
    }

    /// The quality picker's confirm (Android `QualitySelectionDialog.onConfirm`):
    /// remember the format, open the voice panel, and start recording when the
    /// microphone is already permitted. Otherwise the panel shows its
    /// permission row and Start is a no-op until the user grants access (the
    /// recorder's `.failed` + "not supported" surfaces any device limitation).
    private func openVoicePanel(format: VoiceMessageFormat) {
        selectedVoiceFormat = format
        voicePanelOpen = true
        if AVAudioSession.sharedInstance().recordPermission == .granted {
            startVoiceRecording(format: format)
        }
    }

    /// Start recording a voice message with the chosen profile. A capture or
    /// permission failure is reflected in `voiceRecorder` state (the panel's
    /// ready row shows the error; `lastFailureWasUnsupported` shows the
    /// dedicated unsupported row).
    private func startVoiceRecording(format: VoiceMessageFormat) {
        do {
            _ = try voiceRecorder.start(format: format)
        } catch {
            // `start` already set the recorder's `.failed` state +
            // `errorMessage`; nothing else to do (the panel surfaces it).
            logger.info("Voice recording start failed: \(error.localizedDescription)")
        }
    }

    @State private var isSyncing = false

    #if os(iOS)
    /// Whether we are currently sharing location with this conversation's peer.
    private var isSharingLocation: Bool {
        appServices.locationSharingManager?.isSharing(with: conversation.destinationHash) ?? false
    }
    #endif

    private var trailingToolbar: some View {
        HStack(spacing: 16) {
            #if os(iOS)
            // Voice call — opens the codec picker, then places an LXST voice
            // call to the peer's telephony destination (resolved from their
            // identity). Restored after the Phase 0 migration removed it.
            // Only shown when a CallManager exists (telephony wired); otherwise
            // the codec sheet would open and then silently no-op on the nil
            // callManager guard, giving the user no feedback.
            if appServices.callManager != nil {
                Button(action: { showCodecSheet = true }) {
                    Image(systemName: "phone.fill")
                        .font(.system(size: 16))
                        .foregroundStyle(Theme.textPrimary)
                }
                .accessibilityIdentifier("voice_call_button")
                .accessibilityLabel("Voice call")
            }

            // Location sharing toggle
            Button(action: {
                guard let locManager = appServices.locationSharingManager else { return }
                if locManager.isSharing(with: conversation.destinationHash) {
                    locManager.stopSharing(with: conversation.destinationHash)
                } else {
                    showLocationConfirm = true
                }
            }) {
                Image(systemName: isSharingLocation ? "location.fill" : "location.slash")
                    .font(.system(size: 16))
                    .foregroundStyle(isSharingLocation ? .green : Theme.textPrimary)
            }
            // Stable handle for the Tests/interop/ harness so Maestro can
            // toggle sharing without point-percent taps. The accessibility
            // label flips so VoiceOver narrates the current intent of a tap.
            .accessibilityIdentifier("location_share_toggle")
            .accessibilityLabel(isSharingLocation ? "Stop sharing location" : "Share my location")
            #endif

            // More options menu
            Menu {
                Button {
                    showTextSizePicker = true
                } label: {
                    Label("Text Size", systemImage: "textformat.size")
                }
                .accessibilityIdentifier("text_size_menu_item")

                Divider()

                Button {
                    Task {
                        isSyncing = true
                        defer { isSyncing = false }
                        await appServices.propagationManager?.syncNow(userInitiated: true)
                        await viewModel?.loadMessages()
                    }
                } label: {
                    Label("Sync Messages", systemImage: "arrow.clockwise")
                }

                Button {
                    Task {
                        let newValue = !isSavedContact
                        if newValue {
                            try? await messageRepository.ensureConversation(
                                conversation.destinationHash,
                                displayName: conversation.displayName
                            )
                        }
                        try? await messageRepository.setFavorite(conversation.destinationHash, isFavorite: newValue)
                        await MainActor.run {
                            isSavedContact = newValue
                            NotificationCenter.default.post(
                                name: IncomingMessageHandler.messageReceivedNotification,
                                object: nil
                            )
                        }
                    }
                } label: {
                    Label(
                        isSavedContact ? "Remove from Contacts" : "Add to Contacts",
                        systemImage: isSavedContact ? "star.slash" : "star"
                    )
                }
            } label: {
                Image(systemName: "ellipsis")
                    .font(.system(size: 16))
                    .foregroundStyle(Theme.textPrimary)
            }
        }
    }

    // MARK: - Actions

    private var messageTextBinding: Binding<String> {
        Binding(
            get: { messageText },
            set: { newValue in
                if let composerLifecycle {
                    composerLifecycle.userEdited(newValue) { messageText = $0 }
                } else {
                    messageText = newValue
                }
            }
        )
    }

    #if os(iOS)
    private var attachmentPreviewURLBinding: Binding<URL?> {
        Binding(
            get: { attachmentPreviewStore.item?.url },
            set: { newURL in
                if newURL == nil {
                    attachmentPreviewStore.dismiss()
                }
            }
        )
    }
    #endif

    private enum DraftFlushBoundary {
        case navigation
        case background
    }

    private func flushDraft(for boundary: DraftFlushBoundary) {
        let text = messageText
        let lifecycle = composerLifecycle
        Task {
            switch boundary {
            case .navigation:
                await lifecycle?.navigationFlush(text)
            case .background:
                await lifecycle?.backgroundFlush(text)
            }
        }
    }

    private func openMessageLink(_ target: MessageLinkTarget) {
        switch target {
        case .nomadNet:
            nomadNetLinkTarget = target
        case .web(let url), .external(let url):
            openURL(url)
        }
    }

    private func exitAttachmentInteractionState() {
        reactionModeMessage = nil
        attachmentPreviewStore.exitConversation()
    }

    private func openImageAttachment(_ message: Message) {
        guard let data = message.imageData else { return }
        prepareAttachmentPreview(
            data: data,
            suggestedFilename: "image",
            declaredImageFormat: message.imageFormat,
            isImage: true
        )
    }

    private func openFileAttachment(_ message: Message, index: Int) {
        guard let attachments = message.attachments, attachments.indices.contains(index) else { return }
        let attachment = attachments[index]
        prepareAttachmentPreview(data: attachment.data, suggestedFilename: attachment.name)
    }

    private func prepareAttachmentPreview(
        data: Data,
        suggestedFilename: String,
        declaredImageFormat: String? = nil,
        isImage: Bool = false
    ) {
        do {
            let item = try MessageAttachmentPreviewItem(
                data: data,
                suggestedFilename: suggestedFilename,
                declaredImageFormat: declaredImageFormat,
                isImage: isImage
            )
            attachmentPreviewStore.present(item)
        } catch {
            attachmentPreviewError = String(
                localized: "The attachment could not be prepared for preview."
            )
        }
    }

    @ViewBuilder
    private func nomadNetDestination(for target: MessageLinkTarget) -> some View {
        if case .nomadNet(let nodeHash, let path) = target {
            #if COLUMBA_NOMADNET_ENABLED
            if let backend = appServices.backend,
               let identity = appServices.identity {
                NomadNetBrowserView(
                    nodeHash: nodeHash,
                    nodeName: nil,
                    initialPath: path,
                    backend: backend,
                    identity: identity
                )
            } else {
                ContentUnavailableView(
                    "Browser Unavailable",
                    systemImage: "globe",
                    description: Text("The Reticulum backend is not ready.")
                )
            }
            #else
            ContentUnavailableView(
                "Browser Unavailable",
                systemImage: "globe",
                description: Text("NomadNet support is not enabled in this build.")
            )
            #endif
        }
    }

    private func stageImportedFiles(_ urls: [URL]) {
        attachmentImportError = nil
        AppGroupPaths.cleanupStaleOutboundDrafts(
            excluding: Set(attachedFiles.compactMap(\.fileURL))
        )
        guard let directory = AppGroupPaths.outboundDraftDirectoryURL() else {
            attachmentImportError = "Attachments could not be staged because App Group storage is unavailable."
            return
        }

        var imported: [RnsFileAttachment] = []
        var stagedURLs: [URL] = []
        var failed = false
        for url in urls {
            guard url.startAccessingSecurityScopedResource() else {
                failed = true
                break
            }
            defer { url.stopAccessingSecurityScopedResource() }
            let stagedURL = directory.appendingPathComponent(UUID().uuidString)
            stagedURLs.append(stagedURL)
            do {
                // Keep security-scoped access active for the entire copy. No
                // Data snapshot is made for the composer or the wire request.
                try FileManager.default.copyItem(at: url, to: stagedURL)
                // copyItem preserves the source date; the draft's age starts
                // at import so an old source file is not immediately stale.
                try? FileManager.default.setAttributes(
                    [.modificationDate: Date()], ofItemAtPath: stagedURL.path
                )
                imported.append(RnsFileAttachment(name: url.lastPathComponent, fileURL: stagedURL))
            } catch {
                failed = true
                break
            }
        }
        if failed {
            for stagedURL in stagedURLs {
                try? FileManager.default.removeItem(at: stagedURL)
            }
            attachmentImportError = "One or more attachments could not be read. Please choose them again."
            return
        }
        attachedFiles.append(contentsOf: imported)
        for attachment in imported {
            if let fileURL = attachment.fileURL {
                AppGroupPaths.retainOutboundDraft(fileURL)
            }
        }
    }

    private func sendMessage() {
        let text = messageText.trimmingCharacters(in: .whitespacesAndNewlines)
        let image = attachedImage
        let files = attachedFiles
        // Voice draft (if a recording is finalized and selected in the
        // composer). Captured now so the recorder reset below doesn't race it.
        let voice = pendingVoice
        let replyTarget = viewModel?.replyToMessage
        let replyToId: String? = {
            guard let target = replyTarget,
                  target.isTargetSafe,
                  let hash = target.messageHash else { return nil }
            return hash.map { String(format: "%02x", $0) }.joined()
        }()

        guard !text.isEmpty || image != nil || !files.isEmpty || voice != nil else { return }

        if let composerLifecycle {
            composerLifecycle.clearForSend {
                // Programmatic send clear intentionally bypasses the user-edit path.
                messageText = ""
            }
        } else {
            messageText = ""
        }
        attachedImage = nil
        for attachment in files {
            if let fileURL = attachment.fileURL {
                // Transfer composer ownership to the in-flight send before
                // clearing the composer; another window can now clean only
                // after this send releases its reference.
                AppGroupPaths.retainOutboundDraft(fileURL)
                AppGroupPaths.releaseOutboundDraft(fileURL)
            }
        }
        attachedFiles = []
        // Clear the draft (also clears the recorder's selected recording and
        // its temp file via removeSelected()).
        pendingVoice = nil
        voiceRecorder.removeSelected()
        withAnimation(.easeInOut(duration: 0.25)) {
            viewModel?.replyToMessage = nil
        }

        #if os(iOS)
        let generator = UIImpactFeedbackGenerator(style: .medium)
        generator.impactOccurred()
        #endif

        var imageData: Data?
        var imageFormat: String?
        if let image {
            imageData = image.compressToPreset(selectedImagePreset)
            imageFormat = "jpeg"
            logger.info("Image \(image.size.width)x\(image.size.height) preset=\(selectedImagePreset.rawValue) -> JPEG \(imageData?.count ?? 0) bytes")
        }

        // Image and audio intentionally remain on their legacy Data paths.
        // Ordinary files stay file-backed until the awaited send has staged
        // its bytes; the early composer clear above does not delete drafts.
        let fileAttachments = files.isEmpty ? nil : files

        Task {
            let accepted = await viewModel?.sendMessage(
                text: text,
                imageData: imageData,
                imageFormat: imageFormat,
                fileAttachments: fileAttachments,
                audioAttachment: voice,
                replyToId: replyToId
            ) ?? false
            if accepted, let fileAttachments {
                for attachment in fileAttachments {
                    if let fileURL = attachment.fileURL {
                        AppGroupPaths.removeOutboundDraft(fileURL)
                    }
                }
            }
            if let fileAttachments {
                for attachment in fileAttachments {
                    if let fileURL = attachment.fileURL {
                        AppGroupPaths.releaseOutboundDraft(fileURL)
                    }
                }
            }
        }
    }

    private func scrollToBottom(proxy: ScrollViewProxy, animated: Bool = true) {
        if animated {
            withAnimation(.easeOut(duration: 0.3)) {
                proxy.scrollTo("bottom-anchor", anchor: .bottom)
            }
        } else {
            proxy.scrollTo("bottom-anchor", anchor: .bottom)
        }
    }
}

// MARK: - Image Quality Picker Sheet

@available(iOS 17.0, macOS 14.0, *)
private struct ImageQualityPickerSheet: View {
    var sheetHeight: CGFloat
    @Binding var selectedPreset: SettingsViewModel.ImageQualityPreset
    var onConfirm: () -> Void
    var onCancel: () -> Void

    var body: some View {
        VStack(spacing: 16) {
            Text("Image Quality")
                .font(.headline)
                .foregroundStyle(Theme.textPrimary)
                .padding(.top, 8)

            // The quality options scroll independently while the header and
            // the Cancel/Attach buttons stay pinned. The sheet's height is a
            // @ScaledMetric that grows with the user's Dynamic Type size, so
            // at large text sizes the sheet grows instead of clipping its
            // content (the header used to be pushed off the top and the
            // action buttons off the bottom of the screen - issue #181).
            ScrollView {
                VStack(spacing: 8) {
                    ForEach(SettingsViewModel.ImageQualityPreset.allCases) { preset in
                        Button {
                            selectedPreset = preset
                        } label: {
                            HStack(spacing: 12) {
                                Image(systemName: selectedPreset == preset ? "checkmark.circle.fill" : "circle")
                                    .font(.system(size: 20))
                                    .foregroundStyle(selectedPreset == preset ? Theme.accentColor : .gray)

                                VStack(alignment: .leading, spacing: 2) {
                                    Text(preset.rawValue)
                                        .font(.subheadline.weight(.medium))
                                        .foregroundStyle(Theme.textPrimary)
                                    Text(preset.description)
                                        .font(.caption)
                                        .foregroundStyle(.gray)
                                }

                                Spacer()
                            }
                            .padding(.horizontal, 16)
                            .padding(.vertical, 10)
                            .background(
                                selectedPreset == preset
                                    ? Theme.accentColor.opacity(0.15)
                                    : Color.clear
                            )
                            .clipShape(RoundedRectangle(cornerRadius: 10))
                        }
                    }
                }
            }
            .scrollBounceBehavior(.basedOnSize)
            .padding(.horizontal, 16)

            HStack(spacing: 12) {
                Button("Cancel") { onCancel() }
                    .font(.subheadline.weight(.medium))
                    .foregroundStyle(.gray)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 12)
                    .background(Theme.backgroundTertiary)
                    .clipShape(RoundedRectangle(cornerRadius: 10))

                Button("Attach") { onConfirm() }
                    .font(.subheadline.weight(.medium))
                    .foregroundStyle(.white)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 12)
                    .background(Theme.accentColor)
                    .clipShape(RoundedRectangle(cornerRadius: 10))
            }
            .padding(.horizontal, 16)
            .padding(.bottom, 8)
        }
        // Pin the whole content to exactly the (Dynamic-Type-scaled) detent
        // height. This is what makes the ScrollView between the header and the
        // buttons actually take effect: instead of the sheet proposing
        // unbounded height and clipping both ends, the rows now scroll and the
        // header + Cancel/Attach stay fully visible at every text size
        // (issue #181).
        .frame(height: sheetHeight)
        .background(Theme.backgroundSecondary)
    }
}

// MARK: - UIImage Resize Helper

extension UIImage {
    /// Resize image to fit within a maximum dimension while preserving aspect ratio.
    /// Uses scale factor 1.0 to produce actual-pixel-sized output (matching Sideband behavior).
    func resizedToFit(maxDimension: CGFloat) -> UIImage {
        let ratio = min(maxDimension / size.width, maxDimension / size.height)
        if ratio >= 1.0 { return self }
        let newSize = CGSize(width: size.width * ratio, height: size.height * ratio)
        #if os(iOS)
        UIGraphicsBeginImageContextWithOptions(newSize, false, 1.0)
        draw(in: CGRect(origin: .zero, size: newSize))
        let result = UIGraphicsGetImageFromCurrentImageContext()!
        UIGraphicsEndImageContext()
        return result
        #else
        let newImage = NSImage(size: newSize)
        newImage.lockFocus()
        draw(in: CGRect(origin: .zero, size: newSize), from: CGRect(origin: .zero, size: size), operation: .copy, fraction: 1.0)
        newImage.unlockFocus()
        return newImage
        #endif
    }

    /// Compress image to fit within a quality preset's target size.
    /// Resizes first, then iteratively reduces JPEG quality until within budget.
    func compressToPreset(_ preset: SettingsViewModel.ImageQualityPreset) -> Data? {
        let resized = resizedToFit(maxDimension: preset.maxDimension)
        var quality = preset.initialQuality
        var data = resized.jpegData(compressionQuality: quality)
        while let d = data, d.count > preset.targetSizeBytes, quality > preset.minQuality {
            quality -= 0.10
            data = resized.jpegData(compressionQuality: max(quality, preset.minQuality))
        }
        return data
    }
}

// MARK: - Location Share Sheet

// MARK: - Interactive Pop Gesture Enabler

/// Re-enables the native iOS edge-swipe-to-go-back gesture that
/// `.navigationBarBackButtonHidden(true)` disables.
#if canImport(UIKit)
private struct InteractivePopGestureEnabler: UIViewControllerRepresentable {
    func makeUIViewController(context: Context) -> UIViewController {
        InteractivePopController()
    }
    func updateUIViewController(_ uiViewController: UIViewController, context: Context) {}
}

private class InteractivePopController: UIViewController, UIGestureRecognizerDelegate {
    override func viewDidAppear(_ animated: Bool) {
        super.viewDidAppear(animated)
        navigationController?.interactivePopGestureRecognizer?.isEnabled = true
        navigationController?.interactivePopGestureRecognizer?.delegate = self
    }

    func gestureRecognizerShouldBegin(_ gestureRecognizer: UIGestureRecognizer) -> Bool {
        (navigationController?.viewControllers.count ?? 0) > 1
    }
}
#endif

// MARK: - Swipe to Reply Container

/// Wraps a message bubble to add swipe-right-to-reply gesture.
@available(iOS 17.0, macOS 14.0, *)
struct SwipeToReplyContainer<Content: View>: View {
    let onReply: () -> Void
    @ViewBuilder let content: Content

    @GestureState private var dragOffset: CGFloat = 0

    var body: some View {
        ZStack(alignment: .leading) {
            // Reply icon revealed behind the bubble
            if dragOffset > 10 {
                Image(systemName: "arrowshape.turn.up.left.fill")
                    .font(.system(size: 20))
                    .foregroundStyle(Theme.accentColor.opacity(min(1, dragOffset / 60)))
                    .padding(.leading, 8)
            }

            content
                .offset(x: min(dragOffset * 0.6, 60))
        }
        .animation(.interactiveSpring(response: 0.15, dampingFraction: 0.86), value: dragOffset)
        .simultaneousGesture(
            DragGesture(minimumDistance: 25, coordinateSpace: .local)
                .updating($dragOffset) { value, state, _ in
                    let horizontal = value.translation.width
                    let vertical = abs(value.translation.height)
                    // Only track rightward horizontal swipes
                    if horizontal > 0 && vertical < horizontal * 0.5 {
                        state = horizontal
                    }
                }
                .onEnded { value in
                    let horizontal = value.translation.width
                    let vertical = abs(value.translation.height)
                    if horizontal > 50 && vertical < horizontal * 0.5 {
                        #if canImport(UIKit)
                        UIImpactFeedbackGenerator(style: .medium).impactOccurred()
                        #endif
                        onReply()
                    }
                }
        )
    }
}

// MARK: - Emoji Picker Sheet

/// Grid of popular emoji for reaction selection.
@available(iOS 17.0, macOS 14.0, *)
private struct EmojiPickerSheet: View {
    let onSelect: (String) -> Void
    @Environment(\.dismiss) private var dismiss

    private static let emojis = [
        "👍", "❤️", "😂", "😮", "😢", "😡",
        "🔥", "👏", "🎉", "💯", "✨", "🙏",
        "😍", "🥰", "😊", "😎", "🤣", "😅",
        "😭", "🤔", "🙄", "😏", "🥲", "😋",
        "👀", "💀", "🫡", "🤝", "💪", "✌️",
        "🖤", "💜", "💙", "💚", "💛", "🧡",
        "⭐", "🌟", "⚡", "🌈", "☀️", "🫶",
        "😤", "😱", "🤮", "😴", "🥳", "🤗",
    ]

    private let columns = Array(repeating: GridItem(.flexible(), spacing: 8), count: 8)

    var body: some View {
        VStack(spacing: 16) {
            RoundedRectangle(cornerRadius: 2.5)
                .fill(Color.secondary.opacity(0.4))
                .frame(width: 36, height: 5)
                .padding(.top, 8)

            Text("Choose Reaction")
                .font(.headline)
                .foregroundStyle(Theme.textPrimary)

            LazyVGrid(columns: columns, spacing: 12) {
                ForEach(Self.emojis, id: \.self) { emoji in
                    Button {
                        onSelect(emoji)
                        dismiss()
                    } label: {
                        Text(emoji)
                            .font(.system(size: 28))
                    }
                    .buttonStyle(.plain)
                }
            }
            .padding(.horizontal, 16)

            Spacer()
        }
        .background(Theme.backgroundSecondary)
    }
}

// MARK: - Signal-Style Reaction Overlay

/// Full-screen overlay with emoji bar and action buttons, triggered by long-press on a message.
@available(iOS 17.0, macOS 14.0, *)
struct ReactionOverlay: View {
    let message: Message
    let onReact: (String) -> Void
    let onReply: () -> Void
    let onCopy: () -> Void
    let onSelectText: (() -> Void)?
    let onDetails: () -> Void
    let onDelete: (() -> Void)?
    let canTarget: Bool
    var onRetry: (() -> Void)?
    let onMoreEmoji: () -> Void
    let onDismiss: () -> Void

    private static let quickEmojis = ["👍", "❤️", "😂", "😮", "😢", "😡"]

    static func performSelectText(
        onDismiss: () -> Void,
        onSelectText: () -> Void
    ) {
        onDismiss()
        onSelectText()
    }

    var body: some View {
        ZStack {
            // Dimmed scrim
            Color.black.opacity(0.4)
                .ignoresSafeArea()
                .onTapGesture { onDismiss() }

            VStack(spacing: 12) {
                // Inline emoji bar
                if canTarget {
                    HStack(spacing: 12) {
                    ForEach(Self.quickEmojis, id: \.self) { emoji in
                        Button {
                            onReact(emoji)
                            onDismiss()
                        } label: {
                            Text(emoji)
                                .font(.system(size: 28))
                        }
                        .buttonStyle(.plain)
                    }

                    Button {
                        onDismiss()
                        DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) {
                            onMoreEmoji()
                        }
                    } label: {
                        Image(systemName: "plus.circle.fill")
                            .font(.system(size: 26))
                            .symbolRenderingMode(.hierarchical)
                            .foregroundStyle(.secondary)
                    }
                    .buttonStyle(.plain)
                }
                    .padding(.horizontal, 16)
                    .padding(.vertical, 10)
                    .background(.ultraThinMaterial)
                    .clipShape(Capsule())
                }

                // Message preview
                HStack {
                    if message.isFromMe { Spacer(minLength: 60) }
                    VStack(alignment: .leading, spacing: 6) {
                        if let imageData = message.imageData,
                           let uiImage = UIImage(data: imageData) {
                            Image(platformImage: uiImage)
                                .resizable()
                                .aspectRatio(contentMode: .fit)
                                .frame(maxWidth: 200, maxHeight: 150)
                                .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                        }
                        if !message.content.isEmpty {
                            Text(message.content)
                                .font(.body)
                                .foregroundStyle(message.isFromMe ? .white : Theme.textPrimary)
                                .lineLimit(4)
                        }
                    }
                    .padding(.horizontal, 14)
                    .padding(.vertical, 10)
                    .background(
                        message.isFromMe
                            ? Theme.sentBubbleColor.opacity(0.85)
                            : Theme.receivedBubbleColor
                    )
                    .clipShape(RoundedRectangle(cornerRadius: 18, style: .continuous))
                    if !message.isFromMe { Spacer(minLength: 60) }
                }
                .padding(.horizontal, 16)

                // Action buttons
                HStack(spacing: 0) {
                    if canTarget {
                        actionButton(icon: "arrowshape.turn.up.left", label: "Reply") {
                            onDismiss()
                            onReply()
                        }
                    }

                    if !message.content.isEmpty {
                        actionButton(icon: "doc.on.doc", label: "Copy") {
                            onDismiss()
                            onCopy()
                        }
                    }

                    if let onSelectText {
                        actionButton(
                            icon: "text.cursor",
                            label: String(localized: "Select Text")
                        ) {
                            Self.performSelectText(
                                onDismiss: onDismiss,
                                onSelectText: onSelectText
                            )
                        }
                        .accessibilityIdentifier("select_message_text_action")
                    }

                    actionButton(icon: "info.circle", label: "Details") {
                        onDismiss()
                        onDetails()
                    }

                    if let onRetry {
                        actionButton(icon: "arrow.clockwise", label: "Retry") {
                            self.onDismiss()
                            onRetry()
                        }
                    }

                    if let onDelete {
                        actionButton(icon: "trash", label: "Delete", isDestructive: true) {
                            self.onDismiss()
                            onDelete()
                        }
                    }
                }
                .padding(.horizontal, 8)
                .padding(.vertical, 8)
                .background(.ultraThinMaterial)
                .clipShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
            }
            .padding(.horizontal, 16)
        }
        .transition(.opacity.combined(with: .scale(scale: 0.95)))
    }

    private func actionButton(
        icon: String,
        label: String,
        isDestructive: Bool = false,
        action: @escaping () -> Void
    ) -> some View {
        Button(action: action) {
            VStack(spacing: 4) {
                Image(systemName: icon)
                    .font(.system(size: 20))
                Text(label)
                    .font(.caption2)
            }
            .foregroundStyle(isDestructive ? .red : Theme.textPrimary)
            .frame(maxWidth: .infinity)
            .padding(.vertical, 8)
        }
        .buttonStyle(.plain)
    }
}

#if os(iOS)
/// Bottom sheet for selecting location sharing duration before starting.
private struct LocationShareSheet: View {
    let onStart: (SharingDuration) -> Void
    @State private var selected: SharingDuration = {
        if let raw = UserDefaults.standard.string(forKey: "default_sharing_duration"),
           let duration = SharingDuration.allCases.first(where: { $0.rawValue == raw }) {
            return duration
        }
        return .oneHour
    }()
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(spacing: 20) {
            // Handle bar
            RoundedRectangle(cornerRadius: 2.5)
                .fill(Color.secondary.opacity(0.4))
                .frame(width: 36, height: 5)
                .padding(.top, 8)

            Spacer().frame(height: 8)

            Text("Share Location")
                .font(.title3.bold())

            Text("Your live location will be sent\nperiodically to this contact.")
                .font(.subheadline)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
                .fixedSize(horizontal: false, vertical: true)
                .padding(.horizontal)

            // Duration options
            VStack(spacing: 0) {
                ForEach(SharingDuration.allCases) { duration in
                    Button {
                        selected = duration
                    } label: {
                        HStack {
                            Text(duration.rawValue)
                                .foregroundStyle(Theme.textPrimary)
                            Spacer()
                            if selected == duration {
                                Image(systemName: "checkmark")
                                    .foregroundStyle(.blue)
                                    .fontWeight(.semibold)
                            }
                        }
                        .padding(.horizontal, 16)
                        .padding(.vertical, 14)
                    }
                    if duration != SharingDuration.allCases.last {
                        Divider().padding(.leading, 16)
                    }
                }
            }
            .background(Color(.systemGray6))
            .clipShape(RoundedRectangle(cornerRadius: 12))
            .padding(.horizontal)

            Button {
                onStart(selected)
                dismiss()
            } label: {
                Text("Start Sharing")
                    .font(.headline)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 14)
            }
            .buttonStyle(.borderedProminent)
            .padding(.horizontal)

            Spacer()
        }
    }
}
#endif
