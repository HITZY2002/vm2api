import { useQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { meQueryOptions } from '@/features/auth/queries'

export function GeminiMaintenanceLink() {
  const me = useQuery(meQueryOptions())
  return (
    <span className='block text-sm'>
      {me.data?.role === 'admin' ? (
        <Link
          to='/settings/$tab'
          params={{ tab: 'gemini-config' }}
          className='text-primary underline underline-offset-4'
        >
          查看 Gemini 配置
        </Link>
      ) : (
        <span className='text-muted-foreground'>
          请联系管理员检查服务状态。
        </span>
      )}
    </span>
  )
}
