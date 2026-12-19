import type { Size } from './zoomMath'

interface Props {
  src: string
  name: string
  /** The picture's own size, once it loaded. */
  natural: Size
  turns: number
  zoom: number
  onNatural: (size: Size) => void
  onFail: () => void
}

/** A picture inside the viewer's zoom: drawn at its own size times the zoom,
 * turned about its centre. Its box (turned) is the viewer's content. */
export default function PictureContent({ src, name, natural, turns, zoom, onNatural, onFail }: Props) {
  const known = natural.w > 0 && natural.h > 0
  return (
    <img
      src={src}
      alt={name}
      draggable={false}
      decoding="async"
      onLoad={(e) => {
        const el = e.currentTarget
        if (el.naturalWidth > 0 && el.naturalHeight > 0) onNatural({ w: el.naturalWidth, h: el.naturalHeight })
        else onFail()
      }}
      onError={onFail}
      className="absolute left-1/2 top-1/2 max-w-none select-none shadow-elevation-4"
      style={known
        ? {
          width: natural.w * zoom,
          height: natural.h * zoom,
          transform: `translate(-50%, -50%) rotate(${turns * 90}deg)`,
        }
        : { visibility: 'hidden' }}
    />
  )
}
