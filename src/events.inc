; ============================================================
;  Event queue
;  Ported from the ZX version unchanged in mechanism: a sixteen
;  slot ring of four byte events. Posting to a full queue drops
;  the event silently, which is the right failure here: a lost
;  pointer move is invisible on the next frame, a stalled loop is
;  not.
;
;  EvPoll runs at the end of a frame, after ReadInput, and turns
;  changes in the raw input state into events. Dispatch happens
;  in the same frame, so the model is settled before the next
;  frame paints it.
;
;  The handlers are the phase 1 skeleton's: they count what
;  arrived and echo keys on the status row, so the harness can
;  assert that input reached the ring. Windows and menus take
;  them over in the later phases.
; ============================================================
EVSLOTS         equ     16
EVMASK          equ     EVSLOTS-1

EV_PTRMOVE      equ     1               ; B = PtrX, C = PtrY
EV_BTNDOWN      equ     2               ; B = button mask
EV_BTNUP        equ     3
EV_KEY          equ     4               ; B = key code
EV_TYPES        equ     4

; A = type, B and C = parameters. Carry set if it was dropped.
EvPost:
                push    bc
                push    af
                ld      a,(EvHead)
                inc     a
                and     EVMASK
                ld      hl,EvTail
                cp      (hl)
                jr      z,EvpFull
                ld      e,a
                ld      a,(EvHead)
                ld      l,a
                ld      h,0
                add     hl,hl
                add     hl,hl
                ld      bc,EvQueue
                add     hl,bc
                pop     af
                ld      (hl),a
                inc     hl
                pop     bc
                ld      (hl),b
                inc     hl
                ld      (hl),c
                ld      a,e
                ld      (EvHead),a
                or      a
                ret
EvpFull:
                pop     af
                pop     bc
                ld      hl,EvDropped
                inc     (hl)
                scf
                ret

; Returns A = type, or zero when the queue is empty. B and C carry
; the parameters.
EvNext:
                ld      a,(EvTail)
                ld      hl,EvHead
                cp      (hl)
                jr      z,EvnEmpty
                ld      l,a
                ld      h,0
                add     hl,hl
                add     hl,hl
                ld      bc,EvQueue
                add     hl,bc
                ld      a,(EvTail)
                inc     a
                and     EVMASK
                ld      (EvTail),a
                ld      a,(hl)
                inc     hl
                ld      b,(hl)
                inc     hl
                ld      c,(hl)
                ret
EvnEmpty:
                xor     a
                ret

; Drain the queue. Handlers receive B and C and may post further
; events, which are picked up on the next turn of this loop.
EvDispatch:
                call    EvNext
                or      a
                ret     z
                cp      EV_TYPES+1
                jr      nc,EvDispatch   ; unknown type, discard
                bit     0,a             ; a press or a key: a TILE or a CASCADE
                call    z,ArrFinish     ; under way is finished first (lf-1965)
                dec     a
                add     a,a
                ld      l,a
                ld      h,0
                ld      de,EvHandlers
                add     hl,de
                ld      e,(hl)
                inc     hl
                ld      d,(hl)
                ex      de,hl
                call    EvCallHL
                jr      EvDispatch
EvCallHL:
                jp      (hl)

EvHandlers:
                defw    HdlPtrMove
                defw    HdlBtnDown
                defw    HdlBtnUp
                defw    HdlKey

; The skeleton's handlers. Each bumps its counter in EvCounts so a
; run can be read back: counts are per type, in event order.
HdlPtrMove:
                ld      hl,EvCounts+0
                inc     (hl)
                ld      a,(Dragging)
                or      a
                jp      nz,DdMove
                jp      DskDragMove             ; an icon being dragged, if any
HdlBtnDown:
                ld      hl,EvCounts+1
                inc     (hl)
                ; what was under the pointer, in cells
                ld      a,(PtrX)
                rrca
                rrca
                rrca
                and     $1F
                ld      b,a
                ld      a,(PtrY)
                rrca
                rrca
                rrca
                and     $1F
                ld      c,a
                ld      a,(DgOpenFlag)
                or      a
                jp      nz,DgPress
                ld      a,(MenuOpen)
                or      a
                jr      z,HbdNoMenu
                ; An open menu owns the press: an item is picked, anything
                ; else just shuts it.
                push    bc
                call    HitTest
                pop     bc
                cp      CTL_MENUDROP
                jr      z,HbdPick
                ld      a,$FF
                ld      (MenuPick),a
                jr      HbdShut
HbdPick:
                call    MenuItemAt
                ld      (MenuPick),a
HbdShut:
                ld      a,(MenuOpen)
                ld      (MnLastMenu),a
                call    MenuClose
                ld      a,(MenuPick)
                cp      $FF
                ret     z
                jp      MenuAction
HbdNoMenu:
                push    bc
                call    HitTest
                pop     bc
                ld      (LastHit),a
                cp      CTL_MENUBAR
                jr      z,HbdBar
                ; Windows are above the desktop and below the bar. A press
                ; raises and focuses, because those are the same thing.
                push    bc
                call    WndHitTest
                pop     bc
                cp      CTL_NONE
                jr      nz,HbdWindow
                ; Bare desktop: an icon, if one is under the cell. They lie
                ; under the windows, which is why they are tried last.
                ld      a,(LastHit)
                cp      CTL_DESKTOP
                ret     nz
                call    DskHit
                or      a
                ret     z
                jp      DskPress
HbdWindow:
                ld      (LastHit),a
                push    af
                ld      a,(WndHit)
                call    WndFocusTo
                pop     af
                cp      CTL_CLOSEBOX
                jp      z,WndClose
                cp      CTL_RESIZE
                jp      z,RszStart
                cp      CTL_SCROLL
                jp      z,ScrPress
                cp      CTL_TITLEBAR
                jr      z,HbdGrab
                call    NoteIsFront
                jp      z,NoteMouseStart
                ld      hl,(WinApp)
                ld      de,AppSettings
                or      a
                sbc     hl,de
                jp      z,SetPress
                ld      hl,(WinApp)
                ld      de,AppDesk
                or      a
                sbc     hl,de
                jp      z,DskSetPress
                ld      hl,(WinApp)
                ld      de,AppCommander
                or      a
                sbc     hl,de
                ret     nz
                jp      CmdPress
HbdGrab:        jp      WndGrab
HbdBar:
                call    MenuHitTitle
                or      a
                ret     z
                jp      MenuOpenDrop

HdlBtnUp:
                ld      hl,EvCounts+2
                inc     (hl)
                xor     a
                ld      (Dragging),a
                ld      (NoteMouse),a
                call    RszEnd
                jp      DskRelease              ; an icon pressed opens or drops
HdlKey:
                ld      hl,EvCounts+3
                inc     (hl)
                ld      a,b
                ld      (LastKey),a
                ld      a,(DgOpenFlag)
                or      a
                ld      a,b
                jp      nz,DgKey
                ld      a,(MenuOpen)            ; an open menu owns the keyboard
                or      a
                ret     nz
                ld      a,b                     ; a shortcut, before any
                cp      SC_BASE+1               ; application is offered it
                jp      nc,ScDispatch
                ; The key goes to the front window's application, through
                ; its descriptor, and the window is recomposed afterwards.
                ; With no window it is echoed on the status row instead,
                ; which is the skeleton's habit and the harness's probe.
                ld      a,(WndCount)
                or      a
                jr      z,HkEcho
                push    bc
                ld      a,(WndZ)
                call    WndSelect
                pop     bc
                ld      a,b
                ld      c,APP_KEY
                call    AppCall
                or      a
                ret     z                       ; the key meant nothing to it
                cp      2
                ret     z                       ; painted into its buffer, rows marked
                ld      a,(WndCur)              ; recomposed at the end of the
                call    WndTouch                ; frame, with whatever else
                jp      RowsLiveText            ; changed; the desktop under
                                                ; it did not
HkEcho:
                ld      a,(StatCol)
                ld      c,a
                inc     a
                and     SCRCOLS-1
                ld      (StatCol),a
                ld      a,b
                or      INVBANK                 ; the status band is inverted
                ld      b,STATROW
                jp      PutChar

; Turn raw input state into events. Runs after ReadInput, at the end
; of a frame. Only the left button is reported for now.
EvPoll:
                ld      a,(EvLastBtn)
                ld      c,a
                ld      a,(Buttons)
                ld      (EvLastBtn),a
                xor     c
                bit     1,a             ; did the left button change?
                jr      z,EvpNoBtn
                ld      a,(Buttons)
                ld      b,a
                bit     1,a             ; active low, so zero is pressed
                ld      a,EV_BTNDOWN
                jr      z,EvpBtnGo
                ld      a,EV_BTNUP
EvpBtnGo:
                ld      c,0
                call    EvPost
EvpNoBtn:
                ld      a,(PtrX)
                ld      b,a
                ld      a,(EvLastX)
                cp      b
                jr      nz,EvpMoved
                ld      a,(PtrY)
                ld      b,a
                ld      a,(EvLastY)
                cp      b
                jp      z,KbdPoll
EvpMoved:
                ld      a,(PtrX)
                ld      (EvLastX),a
                ld      b,a
                ld      a,(PtrY)
                ld      (EvLastY),a
                ld      c,a
                ld      a,EV_PTRMOVE
                call    EvPost
                jp      KbdPoll

EvInit:
                xor     a
                ld      (EvHead),a
                ld      (EvTail),a
                ld      (EvDropped),a
                ld      (StatCol),a
                ld      (LastKey),a
                ld      hl,EvCounts
                ld      (hl),a
                inc     hl
                ld      (hl),a
                inc     hl
                ld      (hl),a
                inc     hl
                ld      (hl),a
                ld      a,$FF
                ld      (EvLastBtn),a
                ld      a,(PtrX)
                ld      (EvLastX),a
                ld      a,(PtrY)
                ld      (EvLastY),a
                ret
