import { useEffect, useMemo, useRef, useState } from 'react';
import { WebPubSubClient } from '@azure/web-pubsub-client';
import type { AgentMessage, ChatStatusResponse } from '../lib/api';

interface StreamOptions {
  taskId: string;
  sessionId: string;
  hubUrl?: string;
  group?: string;
}

export function useChatStream({ taskId, sessionId, hubUrl, group }: StreamOptions) {
  const [messages, setMessages] = useState<AgentMessage[]>([]);
  const [planPayload, setPlanPayload] = useState<ChatStatusResponse['plan'] | null>(null);
  const [connected, setConnected] = useState(false);
  const [connectionError, setConnectionError] = useState<string | null>(null);
  const clientRef = useRef<InstanceType<typeof WebPubSubClient> | null>(null);

  useEffect(() => {
    setMessages([]);
    setPlanPayload(null);
    setConnectionError(null);
    setConnected(false);
    clientRef.current?.stop()?.catch(() => undefined);
    clientRef.current = null;
  }, [taskId, sessionId]);

  useEffect(() => {
    if (!hubUrl || !group) {
      setConnectionError('Realtime streaming is unavailable.');
      return;
    }

    const client = new WebPubSubClient({
      getClientAccessUrl: async () => hubUrl,
      autoNegotiation: false,
    });

  clientRef.current = client;

    const connect = async () => {
      try {
        setConnectionError(null);
        await client.start();
        await client.joinGroup(group);
        setConnected(true);
      } catch {
        setConnectionError('Realtime connection unavailable');
        setConnected(false);
      }
    };

    const reconnectHandler = () => {
      setConnected(false);
    };

    const connectedHandler = () => {
      setConnected(true);
    };

    const messageHandler = (event: any) => {
      // Azure Web PubSub sends data in event.message.data, not event.data
      const messageData = event?.message?.data || event?.data;
      
      if (typeof messageData !== 'string') {
        return;
      }
      try {
        const parsed = JSON.parse(messageData);
        if (parsed?.task_id !== taskId || parsed?.session_id !== sessionId) return;
        if (parsed?.type === 'message' && parsed?.data?.message) {
          setMessages(prev => {
            const already = prev.some(msg => msg.id === parsed.data.message.id);
            return already ? prev : [...prev, parsed.data.message];
          });
        } else if (parsed?.data?.plan) {
          setPlanPayload(parsed.data.plan);
        }
      } catch { /* Ignore malformed events; status polling remains authoritative. */ }
    };

    client.on('connected', connectedHandler);
    client.on('disconnected', reconnectHandler);
    client.on('group-message', messageHandler);

    connect();

    return () => {
      client.off('connected', connectedHandler);
      client.off('disconnected', reconnectHandler);
      client.off('group-message', messageHandler);
      client.stop()?.catch(() => undefined);
      clientRef.current = null;
    };
  }, [hubUrl, group, taskId, sessionId]);

  const state = useMemo(
    () => ({
      taskId,
      sessionId,
      plan: planPayload,
      messages,
      connected,
      connectionError,
    }),
    [taskId, sessionId, planPayload, messages, connected, connectionError]
  );

  return state;
}
