"use client";


interface SkeletonProps {
  className?: string;
  variant?: "text" | "circle" | "rect";
  count?: number;
}

export function Skeleton({ className = "", variant = "rect", count = 1 }: SkeletonProps) {
  const getShapeClass = () => {
    switch (variant) {
      case "circle":
        return "rounded-full";
      case "text":
        return "h-4 rounded";
      case "rect":
      default:
        return "rounded-lg";
    }
  };

  const items = Array.from({ length: count });

  return (
    <>
      {items.map((_, index) => (
        <div
          key={index}
          className={`skeleton ${getShapeClass()} ${className}`}
        />
      ))}
    </>
  );
}

// Complex composite skeletons for specific views
export function ListSkeleton({ avatar = false, rows = 3 }: { avatar?: boolean; rows?: number } = {}) {
  return (
    <div className="overflow-hidden rounded-lg border border-slate-200/80 bg-white">
      {Array.from({ length: rows }).map((_, idx) => (
        <div key={idx} className={`flex items-center gap-3.5 px-5 py-4 ${idx > 0 ? "border-t border-slate-100" : ""}`}>
          {avatar ? <Skeleton variant="circle" className="h-9 w-9 shrink-0" /> : null}
          <div className="flex-1 space-y-2">
            <Skeleton variant="text" className="h-4 w-1/3" />
            <Skeleton variant="text" className="h-3 w-1/2" />
          </div>
        </div>
      ))}
    </div>
  );
}
