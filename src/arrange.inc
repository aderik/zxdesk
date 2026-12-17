; Window arrangements, ported from arrange.inc onto the cell grid.
; Cascade walks back to front from (1, WINTOP+1), two columns and
; one title row per window, clamped to the desktop. Z order is kept.
WndCascade:
                ld      a,(WndCount)
                or      a
                ret     z
                ld      (ArrI),a
ArcLoop:
                ld      hl,ArrI
                dec     (hl)
                call    ArrSelect
                ld      a,(ArrI)
                ld      b,a
                ld      a,(WndCount)
                dec     a
                sub     b
                ld      b,a
                add     a,a
                inc     a
                ld      c,a
                ld      a,(WinW)
                neg
                add     a,SCRCOLS
                cp      c
                jr      c,ArcX
                ld      a,c
ArcX:
                ld      (WinX),a
                ld      (WinOldX),a
                ld      a,b
                add     a,WINTOP+1
                ld      c,a
                ld      a,(WinH)
                neg
                add     a,WINBOTTOM
                cp      c
                jr      c,ArcY
                ld      a,c
ArcY:
                ld      (WinY),a
                ld      (WinOldY),a
                xor     a
                ld      (WinMoved),a
                ld      a,(ArrI)
                or      a
                jr      nz,ArcLoop
                jp      WndRepaintAll

; Tile front to back: whole, halves, left plus two right cells,
; or quarters. Allocate before releasing each old buffer: a refused
; allocation leaves that window's geometry and buffer intact. State
; travels through WndSelect, including each notepad's own document.
; A Commander or picker needs 30x6 for its two panes (lf-1964): with
; one on the desktop the set has full-width cells, a Commander's
; first, front to back, the other windows' after them (ArrRest).
WndTile:
                ld      a,(WndCount)
                or      a
                ret     z
                call    WndFlushRec             ; the live record's app too
                ld      a,(WndCount)
                ld      b,a
                ld      c,0
                ld      hl,WndZ
ArtCount:
                push    bc
                push    hl
                ld      a,(hl)
                call    WndRecAt
                ld      de,WinApp-WinRec
                add     hl,de
                ld      e,(hl)
                inc     hl
                ld      d,(hl)
                ld      hl,AppCommander
                or      a
                sbc     hl,de
                pop     hl
                pop     bc
                jr      nz,ArtCounted
                inc     c
ArtCounted:
                inc     hl
                djnz    ArtCount
                ld      a,(WndCount)
                dec     a
                ld      e,a
                ld      d,0
                ld      hl,ArrTileAt
                add     hl,de
                ld      a,(hl)
                add     a,c
                ld      e,a
                ld      hl,ArrSets
                add     hl,de
                ld      e,(hl)
                ld      hl,ArrTiles
                add     hl,de
                ld      (ArrTab),hl
                ld      a,c
                add     a,a
                add     a,a
                ld      e,a
                add     hl,de
                ld      (ArrRest),hl
                xor     a
                ld      (ArrI),a
ArtLoop:
                call    ArrSelect
                call    RszIsCmd
                ld      hl,ArrTab
                jr      z,ArtCursor
                ld      hl,ArrRest
ArtCursor:
                ld      e,(hl)
                inc     hl
                ld      d,(hl)
                push    hl                      ; the cursor, for ArtNext
                push    de                      ; its cell
                ld      hl,(WinBufP)
                push    hl
                ld      hl,(WinW)               ; old width and height
                push    hl
                ex      de,hl
                inc     hl
                inc     hl
                ld      e,(hl)
                inc     hl
                ld      d,(hl)
                ld      (WinW),de
                ld      hl,0
                ld      (WinBufP),hl
                call    WndAllocBuf
                pop     de
                pop     hl
                jr      nc,ArtAllocated
                ld      (WinW),de
                ld      (WinBufP),hl
                pop     hl
                jr      ArtNext
ArtAllocated:
                call    HeapFree
                pop     hl
                ld      a,(hl)
                ld      (WinX),a
                ld      (WinOldX),a
                inc     hl
                ld      a,(hl)
                ld      (WinY),a
                ld      (WinOldY),a
                xor     a
                ld      (WinMoved),a
                call    RszIsCmd                ; its rows follow the tile's
                call    z,CmdResized            ; height, as a resize's (lf-1949)
ArtNext:
                pop     hl                      ; the cursor's high byte
                ld      d,(hl)
                dec     hl
                ld      e,(hl)
                ex      de,hl
                ld      bc,4
                add     hl,bc
                ex      de,hl
                ld      (hl),e
                inc     hl
                ld      (hl),d
                ld      hl,ArrI
                inc     (hl)
                ld      a,(WndCount)
                cp      (hl)
                jr      nz,ArtLoop
                ld      a,(WndZ)
                call    WndSelect
                jp      WndRepaintAll

ArrSelect:
                ld      a,(ArrI)
                ld      e,a
                ld      d,0
                ld      hl,WndZ
                add     hl,de
                ld      a,(hl)
                jp      WndSelect

ARRDESKH        equ     WINBOTTOM-WINTOP
ARRHALFH        equ     ARRDESKH/2
ARRTHIRDH       equ     7
; ArrSets from the window count: one set for each number of Commanders
; (0 up to the count), as offsets in ArrTiles. The README's table.
ArrTileAt:      defb    0,2,5,9
ArrSets:        defb    0,0
                defb    4,40,40
                defb    12,48,60,60
                defb    24,72,88,104,120
ArrTiles:
                defb    0,WINTOP,32,ARRDESKH                    ; 0: one
                defb    0,WINTOP,16,ARRDESKH                    ; 4: two
                defb    16,WINTOP,16,ARRDESKH
                defb    0,WINTOP,16,ARRDESKH                    ; 12: three
                defb    16,WINTOP,16,ARRHALFH
                defb    16,WINTOP+ARRHALFH,16,ARRDESKH-ARRHALFH
                defb    0,WINTOP,16,ARRHALFH                    ; 24: four
                defb    0,WINTOP+ARRHALFH,16,ARRDESKH-ARRHALFH
                defb    16,WINTOP,16,ARRHALFH
                defb    16,WINTOP+ARRHALFH,16,ARRDESKH-ARRHALFH
                ; with Commanders: the full-width cells first
                defb    0,WINTOP,32,ARRHALFH                    ; 40: two
                defb    0,WINTOP+ARRHALFH,32,ARRDESKH-ARRHALFH
                defb    0,WINTOP,32,ARRHALFH                    ; 48: three, one
                defb    0,WINTOP+ARRHALFH,16,ARRDESKH-ARRHALFH
                defb    16,WINTOP+ARRHALFH,16,ARRDESKH-ARRHALFH
                defb    0,WINTOP,32,ARRTHIRDH                   ; 60: three, two or three
                defb    0,WINTOP+ARRTHIRDH,32,ARRTHIRDH
                defb    0,WINTOP+2*ARRTHIRDH,32,ARRDESKH-2*ARRTHIRDH
                defb    0,WINTOP,32,ARRHALFH                    ; 72: four, one
                defb    0,WINTOP+ARRHALFH,16,ARRDESKH-ARRHALFH
                defb    16,WINTOP+ARRHALFH,16,5
                defb    16,WINTOP+ARRHALFH+5,16,ARRDESKH-ARRHALFH-5
                defb    0,WINTOP,32,ARRTHIRDH                   ; 88: four, two
                defb    0,WINTOP+ARRTHIRDH,32,ARRTHIRDH
                defb    0,WINTOP+2*ARRTHIRDH,16,ARRDESKH-2*ARRTHIRDH
                defb    16,WINTOP+2*ARRTHIRDH,16,ARRDESKH-2*ARRTHIRDH
                defb    0,WINTOP,32,6                           ; 104: four, three
                defb    0,WINTOP+6,32,6
                defb    0,WINTOP+12,32,6
                defb    0,WINTOP+18,32,ARRDESKH-18
                ; four Commanders do not fit 6 high: they overlap by a
                ; row, the front one lowest, so each covers only the
                ; bottom edge of the one behind it.
                defb    0,WINTOP+15,32,ARRDESKH-15              ; 120: four, four
                defb    0,WINTOP+10,32,6
                defb    0,WINTOP+5,32,6
                defb    0,WINTOP,32,6
